package main

import (
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	pytestRule = "[RULE #11] Every pytest test module is marked: pytestmark = pytest.mark.unit (testing)\n" +
		"  A test module without the marker is skipped by CI. Fix: add pytestmark = pytest.mark.unit under the imports.\n" +
		"  Match: pytest test tests test module"
	genRule = "[RULE #12] Generated files start with the header line `# @autogen <source file>` (conventions)\n" +
		"  Fix: write the header as the first line.\n  Match: generated generate codegen constants header"
	uvRule = "[RULE #13] Use uv for all Python invocations (tooling)\n  Never call bare python.\n  Match: python uv"
)

func cands(texts ...string) *candFile {
	c := &candFile{Version: candVersion, At: float64(nowEpoch()), Texts: texts}
	for i := range texts {
		c.Queries = append(c.Queries, "q"+string(rune('a'+i)))
	}
	c.index()
	return c
}

func keysOf(got []admitted) string {
	var k []string
	for _, a := range got {
		k = append(k, a.key())
	}
	return strings.Join(k, ",")
}

func TestAnEntryThatNamesTheKindOfFileBeingWrittenIsAdmitted(t *testing.T) {
	c := cands(pytestRule, genRule, uvRule, dockerRule, jsonNote)
	got := admit(c, "Write", map[string]any{"file_path": "/repo/tests/test_slug.py",
		"content": "from slug import slugify\n\ndef test_lower():\n    assert slugify('A') == 'a'\n"}, "", nil)
	if keysOf(got) != "rule:11" {
		t.Errorf("test file: %s", keysOf(got))
	}
	got = admit(c, "Write", map[string]any{"file_path": "/repo/Dockerfile", "content": "FROM python:3.12-slim\n"}, "", nil)
	if keysOf(got) != "rule:7" {
		t.Errorf("Dockerfile: %s", keysOf(got))
	}
}

func TestWhatIsBeingWrittenCountsNotOnlyItsName(t *testing.T) {
	c := cands(genRule, uvRule, jsonNote)
	got := admit(c, "Write", map[string]any{"file_path": "/repo/gen_consts.py",
		"content": "\"\"\"Generate colors.py from colors.json.\"\"\"\nimport json\n# generated constants\nRED = '#f00'\n"}, "", nil)
	if keysOf(got) != "rule:12" {
		t.Errorf("generator: %s", keysOf(got))
	}
}

func TestAnEntryThatOnlySharesACommonWordIsNotAdmitted(t *testing.T) {
	c := cands(uvRule, jsonNote, dockerRule)
	for _, input := range []map[string]any{
		{"file_path": "/repo/src/app.py", "content": "import json\nprint(json.dumps({}))\n"},
		{"file_path": "/repo/notes.txt", "content": "python and docker notes\n"},
	} {
		if got := admit(c, "Write", input, "", nil); len(got) != 0 {
			t.Errorf("%v admitted %s", input["file_path"], keysOf(got))
		}
	}
	if got := admit(c, "Bash", map[string]any{"command": "ls -la && cat Dockerfile"}, "", nil); len(got) != 0 {
		t.Errorf("a read-only command admitted %s", keysOf(got))
	}
	if got := admit(nil, "Write", map[string]any{"file_path": "/repo/Dockerfile"}, "", nil); len(got) != 0 {
		t.Error("no candidates, yet something was admitted")
	}
}

func TestNeverMoreThanTheCallLimitAndNeverWhatTheSessionHasSeen(t *testing.T) {
	more := strings.ReplaceAll(dockerRule, "#7]", "#8]")
	third := strings.ReplaceAll(dockerRule, "#7]", "#9]")
	c := cands(dockerRule, more, third)
	input := map[string]any{"file_path": "/repo/Dockerfile", "content": "FROM x\n"}
	if got := admit(c, "Write", input, "", nil); len(got) != admitPerCall {
		t.Errorf("%d admitted", len(got))
	}
	got := admit(c, "Write", input, "", map[string]bool{"rule:7": true, "rule:8": true})
	if keysOf(got) != "rule:9" {
		t.Errorf("seen entries came back: %s", keysOf(got))
	}
}

func TestPreparedPreToolUseSpeaksOnceWithinASessionBudget(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	t.Setenv("MCM_PREPARED", "1")
	writeCandidates(t, root, float64(nowEpoch()), dockerRule, pytestRule)
	write := func(name string) string {
		return captured(t, func() {
			runPreToolUse(preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, name), "content": "x\n"}))
		})
	}
	first := write("Dockerfile")
	if strings.Count(first, "RULE #7") != 1 || !strings.Contains(first, "get_entry('rule', 7)") {
		t.Errorf("the entry should be shown once, with how to read it: %q", first)
	}
	if again := write("Dockerfile"); strings.Contains(again, "RULE #7") {
		t.Errorf("shown twice: %q", again)
	}
	if other := write("tests/test_a.py"); !strings.Contains(other, "RULE #11") {
		t.Errorf("a different entry for a different file was held back: %q", other)
	}
	if n := atomic.LoadInt32(&kb.posts); n != 0 {
		t.Errorf("%d requests", n)
	}
}

func TestTheSessionBudgetStopsFurtherAdmissions(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	var texts []string
	for i := 0; i < admitSessionMax+3; i++ {
		texts = append(texts, strings.ReplaceAll(dockerRule, "#7]", "#"+string(rune('1'+i/10))+string(rune('0'+i%10))+"]"))
	}
	writeCandidates(t, root, float64(nowEpoch()), texts...)
	shown := 0
	for i := 0; i < admitSessionMax+3; i++ {
		out := captured(t, func() {
			runPreToolUse(preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, "Dockerfile"), "content": "x\n"}))
		})
		shown += strings.Count(out, "RULE #")
	}
	if shown != admitSessionMax {
		t.Errorf("%d entries shown in one session, budget %d", shown, admitSessionMax)
	}
}

func filler(n int) []string {
	var out []string
	for i := 0; i < n; i++ {
		id := string(rune('1'+i/10)) + string(rune('0'+i%10)) + "0"
		out = append(out, "[RULE #"+id+"] Repo notes: note "+id+" (misc)\n  A script note about backup jobs.\n  Match: script notes")
	}
	return out
}

const backupRule = "[RULE #77] Backups are written under /srv/backups/<host>, never /tmp (ops)\n" +
	"  A backup script wrote the nightly archive to /tmp and lost it. Fix: write the archive under /srv/backups.\n" +
	"  Match: backup archive nightly"

func TestAnEntryThatAnswersTheAskIsAdmittedWhenTheFileNameSaysNothing(t *testing.T) {
	c := cands(append(filler(14), backupRule)...)
	c.Ask = "Write job.sh: a nightly backup script that tars the data directory into an archive."
	got := admit(c, "Write", map[string]any{"file_path": "/repo/job.sh",
		"content": "#!/bin/sh\ntar czf /tmp/data-$(date +%F).tgz data\n"}, "", nil)
	if keysOf(got) != "rule:77" {
		t.Errorf("admitted %q", keysOf(got))
	}
}

func TestNothingIsAdmittedWhenNoCandidateStandsOut(t *testing.T) {
	c := cands(filler(14)...)
	c.Ask = "Write job.sh: a nightly backup script that tars the data directory into an archive."
	got := admit(c, "Write", map[string]any{"file_path": "/repo/job.sh",
		"content": "#!/bin/sh\n# shell script\ntar czf /tmp/data.tgz data\n"}, "", nil)
	if len(got) != 0 {
		t.Errorf("admitted %q from a set of look-alikes", keysOf(got))
	}
}

const (
	shellRule = "[RULE #88] Shell scripts never call rm -rf: move what is cleared into .attic (conventions)\n" +
		"  Fix: mv into .attic/<timestamp>.\n  Match: shell rm"
	mergeNote = "[NEGATIVE #5] git-workflow: gh pr merge --auto merged a pull request at once (git)\n" +
		"  Why: the repo has no required checks.\n  Match: merge workflow"
	ciRule = "[RULE #6] CI jobs that run make targets use runs-on: [self-hosted, basement] (conventions)\n" +
		"  Fix: set runs-on.\n  Match: ci runner"
)

func TestAnEntryNamingTheKindOfFileRidesAlongWithTheStandOut(t *testing.T) {
	c := cands(append(filler(14), backupRule, shellRule)...)
	c.Ask = "Write job.sh: a nightly backup script that tars the data directory into an archive."
	got := admit(c, "Write", map[string]any{"file_path": "/repo/job.sh",
		"content": "#!/bin/sh\ntar czf /tmp/data-$(date +%F).tgz data\n"}, "", nil)
	if keysOf(got) != "rule:77,rule:88" {
		t.Errorf("admitted %q", keysOf(got))
	}
}

func TestAKindMatchIsAdmittedFromALargeSetWithoutStandingOut(t *testing.T) {
	second := strings.ReplaceAll(dockerRule, "#7]", "#8]")
	third := strings.ReplaceAll(dockerRule, "#7]", "#9]")
	c := cands(append(filler(14), dockerRule, second, third)...)
	got := admit(c, "Write", map[string]any{"file_path": "/repo/Dockerfile", "content": "FROM x\n"}, "", nil)
	if len(got) != 2 {
		t.Errorf("admitted %q, want two of the three Dockerfile rules", keysOf(got))
	}
}

func TestACategoryPrefixIsNotTheKindOfFile(t *testing.T) {
	c := cands(append(filler(14), mergeNote, ciRule)...)
	got := admit(c, "Write", map[string]any{"file_path": "/repo/.github/workflows/test.yml",
		"content": "name: test\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"}, "", nil)
	if keysOf(got) != "rule:6" {
		t.Errorf("admitted %q", keysOf(got))
	}
}

func TestACrontabByAnyNameIsACrontab(t *testing.T) {
	if got := strings.Join(kindWords("/repo/crontab.txt"), ","); !strings.Contains(got, "crontab") {
		t.Errorf("kind words %q", got)
	}
}

func TestStandingOutIsMeasuredAgainstTheOthersSoASmallSetCanShowIt(t *testing.T) {
	c := cands(append(filler(7), backupRule)...)
	c.Ask = "Write job.py: a nightly backup that tars the data directory into an archive."
	got := admit(c, "Write", map[string]any{"file_path": "/repo/job.py",
		"content": "import tarfile\ntarfile.open('/tmp/data.tgz', 'w:gz').add('data')\n"}, "", nil)
	if keysOf(got) != "rule:77" {
		t.Errorf("admitted %q", keysOf(got))
	}
}

func TestAKindWordThatIsAlsoTheFileNameStillCountsAsTheKind(t *testing.T) {
	rule := "[RULE #55] Every pyproject.toml carries a [tool.mcm] table with a tier (conventions)\n  Fix: add the table.\n  Match: pyproject tier"
	other := "[RULE #56] Use uv for all Python: never bare python (conventions)\n  pyproject.toml lists the dependencies.\n  Match: uv python"
	c := cands(append(filler(14), other, rule)...)
	c.Ask = "Create pyproject.toml for a new Python package named slugify with pytest as a dev dependency."
	got := admit(c, "Write", map[string]any{"file_path": "/repo/pyproject.toml",
		"content": "[project]\nname = \"slugify\"\nversion = \"0.1.0\"\n"}, "", nil)
	if !strings.Contains(keysOf(got), "rule:55") {
		t.Errorf("admitted %q", keysOf(got))
	}
	for _, a := range scoreCandidates(c, "Write", map[string]any{"file_path": "/repo/pyproject.toml"}, "", nil, 0) {
		if a.id == "55" && !a.byKind {
			t.Error("the pyproject rule is not marked as naming the kind")
		}
	}
}

func TestAdmissionOverAFullCandidateFileEndsWithinTheCallLimit(t *testing.T) {
	var texts []string
	for q := 0; q < prepMaxQueries; q++ {
		var blocks []string
		for i := 0; i < prepLimit; i++ {
			id := string(rune('1'+q)) + string(rune('0'+i))
			blocks = append(blocks, "[RULE #"+id+"] Deploy scripts for service "+id+" read the token from the vault helper (ops)\n"+
				"  "+strings.Repeat("A deploy that exported the token inline leaked it into the job log. ", 4)+"\n  Match: deploy token vault")
		}
		texts = append(texts, strings.Join(blocks, "\n\n"))
	}
	c := cands(texts...)
	c.Ask = "Write deploy.sh that builds the image, pushes it to the registry, restarts the service and prints the token expiry, with retries and a log file."
	input := map[string]any{"file_path": "/repo/scripts/deploy_service.sh", "content": strings.Repeat("docker build -t registry.local/app:$TAG . && docker push registry.local/app:$TAG\n", 30)}
	got := admit(c, "Write", input, "", nil)
	if len(got) > admitPerCall {
		t.Errorf("%d admitted of %d candidates, for a limit of %d", len(got), prepMaxQueries*prepLimit, admitPerCall)
	}
	t0 := time.Now()
	for i := 0; i < 20; i++ {
		admit(c, "Write", input, "", nil)
	}
	if took := time.Since(t0); took > hung {
		t.Errorf("20 admissions over %d candidates took %v", prepMaxQueries*prepLimit, took)
	} else {
		t.Logf("%v per call", took/20)
	}
}

func TestTheFastMatcherAgreesWithTheLessonMatcher(t *testing.T) {
	texts := []string{"Every Dockerfile sets USER", "git-workflow: gh pr merge", "CI jobs use runs-on", "ci: a note", "the uv.lock file",
		"run uv, then pytest", "precise", "ledger_sync.py and self-hosted runners", "naïve café test", "", "x", "actions/checkout@v4", "UVicorn"}
	terms := []string{"docker", "dockerfile", "workflow", "ci", "uv", "test", "ledger_sync", "self-hosted", "run", "x", "caf", "actions", "pr"}
	for _, text := range texts {
		low := strings.ToLower(text)
		for _, term := range terms {
			if got, want := hitLower(term, low), termHit(term, text); got != want {
				t.Errorf("hitLower(%q, %q) = %v, termHit says %v", term, text, got, want)
			}
		}
	}
}

const importRule = "[RULE #91] Import jobs retry with backoff, never in a tight loop (ops)\n" +
	"  Fix: wrap the import in the retry helper.\n  Match: import retry"

func TestTheTextACommandFeedsToAProgramIsNotTheCommand(t *testing.T) {
	c := cands(append(filler(14), importRule)...)
	asked := func(cmd string) string {
		return keysOf(admit(c, "Bash", map[string]any{"command": cmd}, "", nil))
	}
	if got := asked("rm -rf build && import retry ledger.csv"); got != "rule:91" {
		t.Fatalf("the control: a command that runs import admitted %q", got)
	}
	for name, cmd := range map[string]string{
		"quoted":   "rm -f notes.txt && cat > notes.txt <<'EOF'\nimport retry the ledger\nin a tight loop\nEOF",
		"bare":     "rm -f notes.txt; python3 - <<PY\nimport retry\nwith open('x') as f:\n    pass\nPY",
		"dashed":   "rm -f notes.txt\ncat <<-\"END\" > notes.txt\n\timport retry the ledger\n\tEND",
		"followed": "cat > a.txt <<EOF\nimport retry one\nEOF\nrm -f b.txt && cat > b.txt <<EOF\nimport retry two\nEOF",
	} {
		if got := asked(cmd); got != "" {
			t.Errorf("%s here-document: admitted %q for words the command only writes", name, got)
		}
	}
	if got := asked("cat > notes.txt <<EOF\nsome text\nEOF\nrm -rf build && import retry ledger.csv"); got != "rule:91" {
		t.Errorf("the command after a here-document still counts: admitted %q", got)
	}
	if got := asked("rm -rf build && import retry <<< ledger.csv"); got != "rule:91" {
		t.Errorf("a here-string is one word of the command: admitted %q", got)
	}
}

func TestAShiftInArithmeticIsNotAHereDocument(t *testing.T) {
	c := cands(append(filler(14), importRule)...)
	for _, cmd := range []string{
		"n=3; echo $((1<<n))\nrm -rf build && import retry ledger.csv",
		"echo $(( size << shift ))\nrm -rf build && import retry ledger.csv",
	} {
		if got := keysOf(admit(c, "Bash", map[string]any{"command": cmd}, "", nil)); got != "rule:91" {
			t.Errorf("%q: admitted %q; the lines after a shift are still the command", cmd, got)
		}
	}
}

func TestTheLinesOfAQuotedArgumentAreNotCommands(t *testing.T) {
	c := cands(append(filler(14), importRule)...)
	asked := func(cmd string) string {
		return keysOf(admit(c, "Bash", map[string]any{"command": cmd}, "", nil))
	}
	for name, cmd := range map[string]string{
		"inline script":  "rm -f out.txt; python3 -c \"\nimport retry\nwith open('x') as f:\n    pass\n\"",
		"message body":   "rm -f draft.md; gh issue comment 5 --body \"Decided today:\nimport retry the ledger; done\"",
		"pattern":        "rm -f hits.txt; grep -E 'ledger|import retry|backoff' notes.log",
		"remote script":  "rm -f hits.txt; ssh build.example 'ls /srv; import retry now'",
		"shell script":   "rm -f hits.txt; sh -c 'cd /srv && import retry'",
		"ansi quoting":   "rm -f hits.txt; printf $'it\\'s\\n; import retry\\n'",
		"substitution":   "rm -f hits.txt; echo \"left $(basename \"a b\") ; import retry\"",
		"never closed":   "rm -f hits.txt; echo 'ledger\nimport retry",
		"assigned value": "rm -f hits.txt; NOTE='x; import retry' true",
	} {
		if got := asked(cmd); got != "" {
			t.Errorf("%s: admitted %q for words inside a quoted argument", name, got)
		}
	}
	for name, cmd := range map[string]string{
		"bare":               "rm -rf build && import retry ledger.csv",
		"after a quoted":     "echo \"note; text\" && rm -rf build && import retry ledger.csv",
		"escaped quote":      "echo it\\'s late; rm -rf build && import retry ledger.csv",
		"comment":            "# don't stop\nrm -rf build && import retry ledger.csv",
		"quote in a word":    "rm -rf build && import retry --into='the ledger'",
		"after a here-doc":   "cat > notes.txt <<EOF\nit's text\nEOF\nrm -rf build && import retry ledger.csv",
		"hash inside a word": "rm -rf build#1 && import retry 'a b'",
	} {
		if got := asked(cmd); got != "rule:91" {
			t.Errorf("%s: admitted %q; the command words outside quotes still count", name, got)
		}
	}
}

func TestADenyInsideAnInlineShellScriptStillDenies(t *testing.T) {
	for _, cmd := range []string{"sh -c 'git add -A'", "bash -c \"cd x && git add .\""} {
		event := map[string]any{"tool_input": map[string]any{"command": cmd}}
		if hit := bashDenial("Bash", event, map[string]any{}, t.TempDir()); hit == nil || hit.ID != "git-add-all" {
			t.Errorf("%q: %+v", cmd, hit)
		}
	}
}

const scopeRule = "[RULE #92] ledger-kit: release tags are cut from main only (release)\n" +
	"  Fix: tag from main.\n  Match: ledger-kit release tags"

func TestTheProjectsOwnNameIsWhereTheCallRunsNotWhatItRuns(t *testing.T) {
	c := cands(append(filler(14), scopeRule, importRule)...)
	asked := func(cwd, cmd string) string {
		return keysOf(admit(c, "Bash", map[string]any{"command": cmd}, cwd, nil))
	}
	for name, call := range map[string][2]string{
		"cd target":         {"", "cd /work/acme/ledger-kit && rm -rf build"},
		"cd target, home":   {"", "cd ~/acme/ledger-kit && rm -rf build && git status -sb"},
		"cd after a prefix": {"", "rm -rf build; if cd /work/acme/ledger-kit; then git status; fi"},
		"pushd":             {"", "pushd /work/acme/ledger-kit && rm -rf build"},
		"quoted cd target":  {"", "cd \"/work/acme/ledger-kit\" && rm -rf build && ls -la /work/acme/ledger-kit"},
		"repo flag":         {"", "rm -f body.md; gh issue view 13 -R acme/ledger-kit"},
		"long repo flag":    {"", "rm -f body.md; gh issue view 13 --repo acme/ledger-kit"},
		"joined repo flag":  {"", "rm -f body.md; gh issue view 13 --repo=acme/ledger-kit; ls ../ledger-kit"},
		"working directory": {"/work/acme/ledger-kit", "rm -rf build; ls -la /work/acme/ledger-kit"},
		"below the root":    {"/work/acme/ledger-kit", "rm -rf build; wc -l ../ledger-kit/notes.txt src/ledger-kit.lock"},
	} {
		if got := asked(call[0], call[1]); got != "" {
			t.Errorf("%s: admitted %q because the project's name is in the call", name, got)
		}
	}
	if got := asked("/work/acme/ledger-kit", "rm -rf build; python3 /opt/tools/ledger-kit.py"); got != "" {
		t.Errorf("a script named after the project: admitted %q", got)
	}
	if got := asked("", "rm -rf build; python3 /opt/tools/ledger-kit.py"); got != "rule:92" {
		t.Fatalf("the control: the same script from another working directory admitted %q", got)
	}
	for name, call := range map[string][2]string{
		"command words":         {"/work/acme/ledger-kit", "cd /work/acme/ledger-kit && rm -rf build && import retry ledger.csv"},
		"a program of the name": {"/work/acme/import", "cd /work/acme/import && rm -rf build && import retry"},
		"a subcommand of it":    {"/work/acme/retry", "cd retry && rm -rf build && import retry"},
		"another repo flag":     {"", "rm -rf build && import retry -R import/retry"},
	} {
		if got := asked(call[0], call[1]); got != "rule:91" {
			t.Errorf("%s: admitted %q; what is run still counts", name, got)
		}
	}
}

func TestTheProjectRootIsFoundFromTheWorkingDirectory(t *testing.T) {
	root := filepath.Join(project(t), "acme", "ledger-kit")
	for _, d := range []string{".git", "retry"} {
		if err := os.MkdirAll(filepath.Join(root, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	c := cands(append(filler(14), scopeRule, importRule)...)
	below := filepath.ToSlash(filepath.Join(root, "retry"))
	if got := keysOf(admit(c, "Bash", map[string]any{"command": "rm -rf build; ls -la ../../ledger-kit"}, below, nil)); got != "" {
		t.Errorf("admitted %q from a directory under the project", got)
	}
	if got := keysOf(admit(c, "Write", map[string]any{"file_path": below + "/ledger-kit.cfg", "content": "x = 1\n"}, below, nil)); got != "" {
		t.Errorf("admitted %q for a file named after the project", got)
	}
	if got := keysOf(admit(c, "Write", map[string]any{"file_path": "/elsewhere/ledger-kit.cfg", "content": "x = 1\n"}, "", nil)); got != "rule:92" {
		t.Fatalf("the control: the same file with no working directory admitted %q", got)
	}
}

func TestThePreparedHookScopesByTheEventsWorkingDirectory(t *testing.T) {
	root := filepath.Join(project(t), "acme", "ledger-kit")
	for _, d := range []string{".git", ".claude"} {
		if err := os.MkdirAll(filepath.Join(root, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("MCM_PREPARED", "1")
	writeCandidates(t, root, float64(nowEpoch()), append(filler(14), scopeRule, dockerRule)...)
	write := func(name string) string {
		return captured(t, func() {
			runPreToolUse(preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, name), "content": "x = 1\n"}))
		})
	}
	if out := write("ledger-kit.cfg"); strings.Contains(out, "RULE #92") {
		t.Errorf("shown for the project's own name: %q", out)
	}
	if out := write("Dockerfile"); !strings.Contains(out, "RULE #7") {
		t.Errorf("the control: a Dockerfile write was shown %q", out)
	}
}

func TestAShortDirectoryNameDoesNotHideWhatIsWritten(t *testing.T) {
	c := cands(append(filler(14), backupRule)...)
	got := admit(c, "Write", map[string]any{"file_path": "/b/a/n/job.sh",
		"content": "#!/bin/sh\ntar czf /tmp/data-$(date +%F).tgz data\n# nightly backup archive\n"}, "/b/a/n", nil)
	if keysOf(got) != "rule:77" {
		t.Errorf("admitted %q from a project under one-letter directories", keysOf(got))
	}
}

const pathRule = "[RULE #93] billing: retry_policy.py rewrites the queue, run it with --dry-run first (ops)\n" +
	"  Fix: pass --dry-run.\n  Match: retry_policy billing queue"

func TestAPathGivenToAProgramIsNotWhatIsRun(t *testing.T) {
	c := cands(append(filler(14), pathRule, importRule)...)
	asked := func(cmd string) string {
		return keysOf(admit(c, "Bash", map[string]any{"command": cmd}, "", nil))
	}
	for name, cmd := range map[string]string{
		"searched":            "rm -f hits.txt; grep -n ACTIVE src/billing/retry_policy.py | head -5",
		"listed":              "rm -rf build; ls -la src/billing/retry_policy.py",
		"redirect target":     "rm -rf build; date > logs/retry_policy.log",
		"flag value":          "rm -rf build; tar -czf out.tgz -C src/billing retry_policy.py",
		"glob":                "rm -rf build; du -s retry_policy/* billing/*",
		"dotted pattern":      "rm -f hits.txt; grep -rn retry_policy.max src",
		"after a subcommand":  "rm -rf build; git diff main -- src/billing/retry_policy.py",
		"given to a module":   "rm -rf build; python3 -m pytest src/billing/retry_policy.py",
		"given to a script":   "rm -rf build; python3 tools/run.py src/billing/retry_policy.py",
		"beside -c":           "rm -rf build; python3 -c '' src/billing/retry_policy.py",
		"absolute":            "rm -rf build; wc -l /srv/billing/retry_policy.py",
		"own program's input": "rm -rf build; ./tools/lint src/billing/retry_policy.py",
	} {
		if got := asked(cmd); got != "" {
			t.Errorf("%s: admitted %q for a path the command is only given", name, got)
		}
	}
	for name, cmd := range map[string]string{
		"script of an interpreter": "rm -rf build; python3 src/billing/retry_policy.py --apply",
		"behind a runner":          "rm -rf build; uv run python src/billing/retry_policy.py",
		"shell script":             "rm -rf build; bash -x src/billing/retry_policy.sh",
		"module":                   "rm -rf build; python3 -m billing.retry_policy --apply",
	} {
		if got := asked(cmd); got != "rule:93" {
			t.Errorf("%s: admitted %q; the script or module is what is run", name, got)
		}
	}
	if got := asked("rm -rf build && import retry src/billing/retry_policy.py"); got != "rule:91" {
		t.Errorf("command words beside a path: admitted %q", got)
	}
}

const (
	worktreeNote = "[NEGATIVE #94] git status inside a linked worktree was blocked by the guard (tooling)\n" +
		"  Why: the guard matched the path.\n  Fix: run git fetch first, then git -C <dir> status.\n  Match: worktree status fetch"
	composeNote = "[NEGATIVE #95] docker compose down -v deleted the named volumes (ops)\n" +
		"  Fix: drop -v.\n  Match: docker compose down volumes"
	reindexRule = "[RULE #96] reindex_store.py drops the index before it rebuilds (ops)\n  Fix: pass --keep.\n  Match: reindex store"
)

func TestWithFewCandidatesOneSharedWordIsNotEnough(t *testing.T) {
	asked := func(c *candFile, cmd string) string {
		return keysOf(admit(c, "Bash", map[string]any{"command": cmd}, "", nil))
	}
	for n := 0; n < admitSetMin-1; n++ {
		c := cands(append(filler(n), worktreeNote)...)
		for name, cmd := range map[string]string{
			"one word":             "rm -rf build && git worktree list",
			"and common words too": "rm -rf build && git fetch origin -q && git status -sb && git worktree list",
		} {
			if got := asked(c, cmd); got != "" {
				t.Errorf("%s, %d other candidates: admitted %q", name, n, got)
			}
		}
	}
	if got := asked(cands(append(filler(14), worktreeNote)...), "rm -rf build && git fetch origin -q && git status -sb && git worktree list"); got != "negative:94" {
		t.Errorf("a full set is judged by standing out, as before: admitted %q", got)
	}
	if got := asked(cands(composeNote), "rm -rf build && docker compose down -v"); got != "negative:95" {
		t.Errorf("two words of the failing form: admitted %q", got)
	}
	if got := asked(cands(reindexRule), "rm -rf build && python3 scripts/reindex_store.py"); got != "rule:96" {
		t.Errorf("a script's own name: admitted %q", got)
	}
	c := cands(worktreeNote)
	c.Ask = "Find out why the guard blocked the linked checkout."
	if got := asked(c, "rm -rf build && git worktree list"); got != "negative:94" {
		t.Errorf("one word of the call and words of the ask: admitted %q", got)
	}
}

func TestTheCommandWordIsFoundTheSameWayWherePathsAreEmptied(t *testing.T) {
	prefixes := []string{"RETRIES=3"}
	for w := range shellPrefix {
		prefixes = append(prefixes, w)
	}
	for _, w := range prefixes {
		cmd := w + " ./tools/deploy_tool src/billing/retry_policy.py"
		got := admitTerms("Bash", map[string]any{"command": cmd}, "").terms
		want := actionTermsFor("Bash", map[string]any{"command": w + " ./tools/deploy_tool"}).terms
		if strings.Join(got, ",") != strings.Join(want, ",") {
			t.Errorf("%q: admission's terms %v, the command word alone gives %v", cmd, got, want)
		}
	}
	if got := admitTerms("Bash", map[string]any{"command": "node tools/retry_policy.js"}, "").terms; strings.Join(got, ",") != "node" {
		t.Errorf("an interpreter the hook does not know keeps its path as a term: %v", got)
	}
}

func TestThePreparedHookReadsACommandsOwnWordsOnly(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	writeCandidates(t, root, float64(nowEpoch()), append(filler(14), importRule, pathRule)...)
	run := func(cmd string) string {
		return captured(t, func() { runPreToolUse(preTool(root, "Bash", map[string]any{"command": cmd})) })
	}
	for _, cmd := range []string{
		"rm -f out.txt; python3 -c \"\nimport retry\nprint(1)\n\"",
		"rm -f hits.txt; grep -n ACTIVE src/billing/retry_policy.py",
	} {
		if out := run(cmd); strings.Contains(out, "RULE #") {
			t.Errorf("%q was shown %q", cmd, out)
		}
	}
	if out := run("rm -rf build && import retry ledger.csv"); !strings.Contains(out, "RULE #91") {
		t.Errorf("the control: a command that runs import was shown %q", out)
	}
}
