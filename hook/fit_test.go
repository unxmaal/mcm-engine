package main

import (
	"encoding/json"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

type fitTerm struct{ Term, From, Where string }

type fitResult struct {
	Admissible bool               `json:"admissible"`
	Queries    []string           `json:"queries"`
	Candidates int                `json:"candidates"`
	Source     string             `json:"source"`
	Set        int                `json:"set"`
	Admitted   bool               `json:"admitted"`
	Path       string             `json:"path"`
	Score      float64            `json:"score"`
	Why        map[string]float64 `json:"why"`
	Terms      []fitTerm          `json:"terms"`
	Shown      []struct{ Key, Title string }
	Open       *fitResult `json:"open"`
	Failed     string     `json:"lookup_failed"`
	Full       bool       `json:"lookup_full"`
}

func fitOutput(t *testing.T, ev map[string]any) string {
	t.Helper()
	return captured(t, func() { debugFit(event(ev)) })
}

func fitWrite(t *testing.T, ask string) (string, string) {
	t.Helper()
	root := project(t)
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	return root, path
}

func dockerPoint(upto int, entry map[string]any) map[string]any {
	return map[string]any{"upto": upto, "tool_name": "Write", "entry": entry,
		"tool_input": map[string]any{"file_path": "/p/Dockerfile", "content": "FROM x\n"}}
}

func fitKB(t *testing.T) *fakeStore {
	return fakeKB(t, func(q string) string {
		low := strings.ToLower(q)
		switch {
		case strings.Contains(low, "invocations"):
			return uvRule
		case strings.Contains(low, "dockerfile"), strings.Contains(low, "uploader"):
			return dockerRule
		}
		return miss
	})
}

func fitEntry(kind, id, title, fix string) map[string]any {
	return map[string]any{"kind": kind, "id": id, "title": title, "fix": fix}
}

func runFit(t *testing.T, ev map[string]any) []fitResult {
	t.Helper()
	out := captured(t, func() { debugFit(event(ev)) })
	var got struct {
		Results []fitResult `json:"results"`
	}
	if err := json.Unmarshal([]byte(out), &got); err != nil || got.Results == nil {
		t.Fatalf("output %q: %v", out, err)
	}
	return got.Results
}

func TestFitSaysWhetherTheShownEntryWouldBeAdmittedAndWhy(t *testing.T) {
	fitKB(t)
	root := project(t)
	ask := tAsk("Write a Dockerfile for the uploader")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	write := map[string]any{"file_path": filepath.ToSlash(filepath.Join(root, "Dockerfile")), "content": "FROM scratch\n"}
	point := func(tool string, input, entry map[string]any) map[string]any {
		return map[string]any{"upto": len(ask), "tool_name": tool, "tool_input": input, "entry": entry}
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		point("Write", write, fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "add USER 65532")),
		point("Write", write, fitEntry("rule", "13", "Use uv for all Python invocations (tooling)", "")),
		point("Write", write, fitEntry("negative", "99", "ran pip install inside the repo and the lock went stale", "use uv add")),
		point("Read", map[string]any{"file_path": "/p/Dockerfile"}, fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")),
		point("Write", write, fitEntry("rule", "55", "Every Dockerfile pins its base image by digest", "pin the digest")),
	}})
	if len(got) != 5 {
		t.Fatalf("results: %+v", got)
	}
	fits, stored, absent, read, lined := got[0], got[1], got[2], got[3], got[4]
	if !fits.Admissible || fits.Source != "candidates" || !fits.Admitted || fits.Path != "stand-out" || fits.Score <= 0 {
		t.Errorf("an entry that names the kind of file being written: %+v", fits)
	}
	if !has(fits.Queries, "Dockerfile") || fits.Candidates != 1 || fits.Set != 1 || fits.Why["kind_title"] == 0 {
		t.Errorf("what admission was given: %+v", fits)
	}
	named := false
	for _, term := range fits.Terms {
		named = named || (term.Term == "dockerfile" && term.From == "kind" && term.Where == "title")
	}
	if !named {
		t.Errorf("the matching terms: %+v", fits.Terms)
	}
	if len(fits.Shown) != 1 || fits.Shown[0].Key != "rule:7" || !strings.HasPrefix(fits.Shown[0].Title, "Every Dockerfile") {
		t.Errorf("what the prepared hook would show: %+v", fits.Shown)
	}
	if stored.Source != "store" || stored.Admitted || stored.Path != "" || stored.Set != 2 {
		t.Errorf("an entry the store holds but the candidates do not, and that does not fit: %+v", stored)
	}
	if len(stored.Shown) != 1 || stored.Shown[0].Key != "rule:7" {
		t.Errorf("the prepared hook shows what its own candidates hold: %+v", stored.Shown)
	}
	if absent.Source != "line" || absent.Admitted || absent.Set != 2 {
		t.Errorf("an entry the store does not hold: %+v", absent)
	}
	if read.Admissible || read.Admitted || len(read.Shown) != 0 {
		t.Errorf("a read is not a call admission acts on: %+v", read)
	}
	if lined.Source != "line" || !lined.Admitted || lined.Path == "" {
		t.Errorf("an entry built from its lesson line that fits: %+v", lined)
	}
}

func TestFitNamesThePathThatAdmitted(t *testing.T) {
	texts := strings.Join(append(filler(14), backupRule, shellRule), "\n\n")
	fakeKB(t, func(q string) string { return texts })
	root := project(t)
	ask := tAsk("Write job.sh: a nightly backup script that tars the data directory into an archive.")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	point := func(id, title string) map[string]any {
		return map[string]any{"upto": len(ask), "tool_name": "Write", "entry": fitEntry("rule", id, title, ""),
			"tool_input": map[string]any{"file_path": "/repo/job.sh", "content": "#!/bin/sh\ntar czf /tmp/data-$(date +%F).tgz data\n"}}
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		point("77", "Backups are written under /srv/backups/<host>, never /tmp (ops)"),
		point("88", "Shell scripts never call rm -rf: move what is cleared into .attic (conventions)"),
		point("110", "Repo notes: note 110 (misc)")}})
	if len(got) != 3 {
		t.Fatalf("results: %+v", got)
	}
	if !got[0].Admitted || got[0].Path != "stand-out" || got[0].Why["z"] < admitStandOut || got[0].Set != 16 {
		t.Errorf("the entry that stands out: %+v", got[0])
	}
	if !got[1].Admitted || got[1].Path != "kind" || got[1].Source != "candidates" {
		t.Errorf("the entry that names the kind of file: %+v", got[1])
	}
	if got[2].Admitted || got[2].Path != "" || got[2].Source != "candidates" || got[2].Set != 16 {
		t.Errorf("a look-alike: %+v", got[2])
	}
}

func TestFitWithoutPointsOrWithoutSearchAsksNobody(t *testing.T) {
	store := fitKB(t)
	root := project(t)
	ask := tAsk("Write a Dockerfile for the uploader")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	if got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true}); len(got) != 0 {
		t.Errorf("no points: %+v", got)
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{map[string]any{
		"upto": len(ask), "tool_name": "Write", "tool_input": map[string]any{"file_path": "/p/Dockerfile", "content": "FROM x\n"},
		"entry": fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")}}})
	if len(got) != 1 || got[0].Source != "line" || !got[0].Admitted || got[0].Candidates != 0 {
		t.Errorf("without a store the entry comes from its lesson line: %+v", got)
	}
	if n := atomic.LoadInt32(&store.posts); n != 0 {
		t.Errorf("%d requests made", n)
	}
}

func TestFitIsReachedOnlyByItsDebugName(t *testing.T) {
	want := reflect.ValueOf(debugFit).Pointer()
	var names []string
	for name, cmd := range commands {
		if reflect.ValueOf(cmd).Pointer() == want {
			names = append(names, name)
		}
	}
	if len(names) != 1 || names[0] != "x-fit" || preparedOnly["x-fit"] {
		t.Fatalf("debugFit is wired as %v", names)
	}
}

func TestFitAlsoAnswersWithTheGateOnWhichCallsCountSetAside(t *testing.T) {
	fitKB(t)
	root := project(t)
	ask := tAsk("Write a Dockerfile for the uploader")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	docker := fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		map[string]any{"upto": len(ask), "tool_name": "Read", "tool_input": map[string]any{"file_path": "/p/Dockerfile"}, "entry": docker},
		map[string]any{"upto": len(ask), "tool_name": "Bash", "tool_input": map[string]any{"command": "ls -la"},
			"entry": fitEntry("rule", "13", "Use uv for all Python invocations (tooling)", "")},
		map[string]any{"upto": len(ask), "tool_name": "Write", "tool_input": map[string]any{"file_path": "/p/Dockerfile", "content": "FROM x\n"}, "entry": docker},
	}})
	if len(got) != 3 || got[0].Open == nil || got[1].Open == nil || got[2].Open == nil {
		t.Fatalf("results: %+v", got)
	}
	build, list, write := got[0], got[1], got[2]
	if build.Admissible || build.Admitted || len(build.Shown) != 0 {
		t.Errorf("a read is not one admission acts on: %+v", build)
	}
	if !build.Open.Admitted || build.Open.Path == "" || build.Open.Score <= 0 || len(build.Open.Terms) == 0 || len(build.Open.Shown) != 1 {
		t.Errorf("with the gate set aside the entry that fits the file is admitted: %+v", build.Open)
	}
	if list.Open.Admitted || list.Open.Path != "" {
		t.Errorf("with the gate set aside an entry that does not fit stays out: %+v", list.Open)
	}
	if !write.Admitted || !write.Open.Admitted || write.Open.Path != write.Path || write.Open.Score != write.Score {
		t.Errorf("for a call admission acts on, both answers are the same: %+v / %+v", write, write.Open)
	}
}

func TestFitDoesNotTakeAnotherEntryWithTheSameIdForTheOneShown(t *testing.T) {
	fakeKB(t, func(q string) string { return strings.Replace(uvRule, "#13]", "#7]", 1) })
	ask := tAsk("Write a Dockerfile for the uploader")
	root, path := fitWrite(t, ask)
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		dockerPoint(len(ask), fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", ""))}})
	if got[0].Source != "line" || got[0].Set != 2 || !got[0].Admitted {
		t.Errorf("a store copy's rule 7 is another rule: %+v", got[0])
	}
	if !sameEntry("rule", "Every Dockerfile sets USER 65532 before…", "RULE", "Every Dockerfile sets USER 65532 before CMD (containers)") {
		t.Error("a title cut short is still that entry")
	}
	if sameEntry("rule", "Every Dockerfile sets USER 65532 before CMD", "negative", "Every Dockerfile sets USER 65532 before CMD") ||
		sameEntry("rule", "Every Dockerfile sets USER 65532 before CMD", "rule", "Every Dockerfile sets USER 65532 before ENTRYPOINT") ||
		sameEntry("rule", "Every", "rule", "Every Dockerfile sets USER 65532 before CMD") {
		t.Error("another kind, another ending or a few shared letters is not that entry")
	}
}

func TestFitSaysWhenTheStoreCouldNotBeAskedInsteadOfCallingTheEntryAbsent(t *testing.T) {
	ask := tAsk("Write a Dockerfile for the uploader")
	root, path := fitWrite(t, ask)
	docker := fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")
	t.Setenv("MCM_MCP_URL", "http://127.0.0.1:1/mcp")
	t.Setenv("MCM_KB_RULES", "0")
	dead := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{dockerPoint(len(ask), docker)}})
	if dead[0].Failed != "store" {
		t.Errorf("a store that does not answer: %+v", dead[0])
	}
	fitKB(t)
	odd := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		dockerPoint(len(ask), fitEntry("decision", "7", "Some decision nobody listed a scope for", "")),
		dockerPoint(len(ask), docker)}})
	if odd[0].Failed != "kind" || odd[1].Failed != "" {
		t.Errorf("a kind the lookup has no scope for: %+v", odd)
	}
	off := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{dockerPoint(len(ask), docker)}})
	if off[0].Failed != "" {
		t.Errorf("no store was asked for: %+v", off[0])
	}
}

func TestFitSaysWhenALookupFilledItsPageWithoutTheEntry(t *testing.T) {
	var page []string
	for i := 0; i < fitLookupLimit; i++ {
		page = append(page, filler(fitLookupLimit)[i])
	}
	full := strings.Join(page, "\n\n")
	fakeKB(t, func(q string) string {
		if strings.Contains(q, "pinned") {
			return full
		}
		return miss
	})
	ask := tAsk("Write a Dockerfile for the uploader")
	root, path := fitWrite(t, ask)
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		dockerPoint(len(ask), fitEntry("rule", "5", "Base images are pinned by digest", "")),
		dockerPoint(len(ask), fitEntry("rule", "6", "Nothing in the store resembles this one", ""))}})
	if got[0].Source != "line" || !got[0].Full {
		t.Errorf("a full page without the entry may have cut it off: %+v", got[0])
	}
	if got[1].Source != "line" || got[1].Full {
		t.Errorf("a short answer without the entry means it is absent: %+v", got[1])
	}
}

func TestFitGivesNoAnswerForCutsItCannotHonour(t *testing.T) {
	fitKB(t)
	one, two := tAsk("Write a Dockerfile for the uploader"), tAsk("now the ledger")
	root, path := fitWrite(t, one+two)
	docker := fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")
	back := fitOutput(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{
		dockerPoint(len(one)+len(two), docker), dockerPoint(len(one), docker)}})
	past := fitOutput(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{dockerPoint(len(one)+len(two)+9, docker)}})
	gone := fitOutput(t, map[string]any{"cwd": root, "transcript_path": filepath.Join(root, "missing.jsonl"), "points": []any{dockerPoint(1, docker)}})
	for name, out := range map[string]string{"cuts that go backwards": back, "a cut past the end": past, "a transcript that cannot be read": gone} {
		if strings.Contains(out, "results") {
			t.Errorf("%s got an answer: %q", name, out)
		}
	}
	ok := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{
		dockerPoint(len(one), docker), dockerPoint(len(one), docker), dockerPoint(len(one)+len(two), docker)}})
	if len(ok) != 3 {
		t.Errorf("cuts in order, repeats included: %+v", ok)
	}
}

func TestFitBuildsItsQueriesFromTheCallThatCameLast(t *testing.T) {
	fitKB(t)
	ask := tAsk("tidy up")
	root, path := fitWrite(t, ask)
	docker := fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")
	with := dockerPoint(len(ask), docker)
	with["last"] = map[string]any{"tool_name": "Bash", "tool_input": map[string]any{"command": "terraform apply -auto-approve"}}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{dockerPoint(len(ask), docker), with}})
	if has(got[0].Queries, "terraform") || !has(got[1].Queries, "terraform") {
		t.Errorf("queries without and with a last call: %v / %v", got[0].Queries, got[1].Queries)
	}
}

func TestFitListsTheTermsAdmissionScoredNotTheHereDocumentBody(t *testing.T) {
	texts := strings.Join(append(filler(14), importRule), "\n\n")
	fakeKB(t, func(q string) string { return texts })
	ask := tAsk("tidy the notes")
	root, path := fitWrite(t, ask)
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{map[string]any{
		"upto": len(ask), "tool_name": "Bash", "entry": fitEntry("rule", "91", "Import jobs retry with backoff, never in a tight loop (ops)", ""),
		"tool_input": map[string]any{"command": "rm -f notes.txt && cat > notes.txt <<'EOF'\nimport retry the ledger\nEOF"}}}})
	if !got[0].Admissible || got[0].Admitted || got[0].Open.Admitted {
		t.Errorf("words the command only writes: %+v", got[0])
	}
	for _, term := range append(got[0].Terms, got[0].Open.Terms...) {
		if term.Term == "import" || term.Term == "retry" {
			t.Errorf("a term admission never scored is listed: %+v", term)
		}
	}
}

func TestFitListsNoTermFromInsideAQuotedArgument(t *testing.T) {
	texts := strings.Join(append(filler(14), importRule), "\n\n")
	fakeKB(t, func(q string) string { return texts })
	ask := tAsk("tidy the notes")
	root, path := fitWrite(t, ask)
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{map[string]any{
		"upto": len(ask), "tool_name": "Bash", "entry": fitEntry("rule", "91", "Import jobs retry with backoff, never in a tight loop (ops)", ""),
		"tool_input": map[string]any{"command": "rm -f out.txt; python3 -c \"\nimport retry\nprint(1)\n\""}}}})
	if !got[0].Admissible || got[0].Admitted || got[0].Open.Admitted {
		t.Errorf("words of an inline script: %+v", got[0])
	}
	for _, term := range append(got[0].Terms, got[0].Open.Terms...) {
		if term.Term == "import" || term.Term == "retry" {
			t.Errorf("a term admission never scored is listed: %+v", term)
		}
	}
}

func TestFitScopesByTheWorkingDirectoryOfThePoint(t *testing.T) {
	texts := strings.Join(append(filler(14), scopeRule), "\n\n")
	fakeKB(t, func(q string) string { return texts })
	ask := tAsk("tidy the notes")
	root, path := fitWrite(t, ask)
	point := func(cwd string) map[string]any {
		return map[string]any{"upto": len(ask), "tool_name": "Bash", "cwd": cwd,
			"entry":      fitEntry("rule", "92", "ledger-kit: release tags are cut from main only (release)", ""),
			"tool_input": map[string]any{"command": "rm -rf build; python3 /opt/tools/ledger-kit.py"}}
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true,
		"points": []any{point(""), point("/work/acme/ledger-kit")}})
	if !got[0].Open.Admitted {
		t.Fatalf("the control: with no working directory the entry is admitted: %+v", got[0])
	}
	if got[1].Open.Admitted || len(got[1].Open.Terms) != 0 {
		t.Errorf("the project's own name still counted: %+v", got[1])
	}
}
