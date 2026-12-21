package main

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/xml"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"testing"
	"time"
)

// #404, the schedule: an unattended run that is quiet, bounded and leaves a line status reads, and the entry
// each system's own scheduler takes, printed and never started by this program.

const schedEnvKey = "sk-planted-404-ENV-do-not-echo"

func schedKeyFile(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "key")
	os.WriteFile(path, []byte(rumTestKey+"\n"), 0o600)
	makePrivate(path, false)
	t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", path)
	return path
}

// schedTool runs one of the system's own checkers, with an end.
func schedTool(name string, args ...string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.WaitDelay = time.Second
	return cmd.CombinedOutput()
}

func schedDir() string {
	file, _ := defaultServerFile()
	return filepath.Dir(file)
}

func jsonOf(v any) string {
	raw, _ := json.Marshal(v)
	return string(raw)
}

func schedState(t *testing.T, dir string) rumState {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(dir, "ruminate-state.json"))
	if err != nil {
		t.Fatalf("no state line: %v", err)
	}
	var s rumState
	if json.Unmarshal(raw, &s) != nil {
		t.Fatalf("the state line is not JSON: %s", raw)
	}
	return s
}

func schedClock(t *testing.T, at time.Time) *time.Time {
	t.Helper()
	now, old := at, rumNow
	rumNow = func() time.Time { return now }
	t.Cleanup(func() { rumNow = old })
	return &now
}

func schedFilesUnder(root string) []string {
	var out []string
	filepath.Walk(root, func(path string, info os.FileInfo, err error) error {
		if err == nil && !info.IsDir() {
			rel, _ := filepath.Rel(root, path)
			out = append(out, filepath.ToSlash(rel))
		}
		return nil
	})
	sort.Strings(out)
	return out
}

func TestTheEntryForEachSystemParsesNamesThisBinaryAndCarriesNoSecret(t *testing.T) {
	bin := filepath.Join(t.TempDir(), "a dir with spaces", "mcm-hook")
	if runtime.GOOS == "windows" {
		bin += ".exe"
	}
	os.MkdirAll(filepath.Dir(bin), 0o755)
	os.WriteFile(bin, []byte("#!/bin/sh\nexit 0\n"), 0o755)
	home := t.TempDir()
	for _, system := range []string{"darwin", "linux", "cron", "windows"} {
		plan, err := schedulePlan(system, bin, 6, schedDirs{home: home, config: filepath.Join(home, "cfg"), uid: "501"})
		if err != nil {
			t.Fatalf("%s: %v", system, err)
		}
		all := plan.on + plan.off
		for _, f := range plan.files {
			all += f.path + f.body
		}
		if !strings.Contains(all, bin) || !strings.Contains(all, "--unattended") || strings.Contains(all, "KEY") || strings.Contains(all, "MCM_") {
			t.Errorf("%s: the entry must name the binary and the mode and carry no setting:\n%s", system, all)
		}
		switch system {
		case "darwin":
			body := plan.files[0].body
			var doc struct {
				XMLName xml.Name
			}
			if xml.Unmarshal([]byte(body), &doc) != nil || doc.XMLName.Local != "plist" || !strings.Contains(body, "<key>StartInterval</key>\n\t<integer>21600</integer>") {
				t.Errorf("darwin: not the plist it should be:\n%s", body)
			}
			if !strings.HasPrefix(plan.files[0].path, filepath.Join(home, "Library", "LaunchAgents")) || !strings.Contains(plan.on, "launchctl bootstrap gui/501") {
				t.Errorf("darwin: %s, %s", plan.files[0].path, plan.on)
			}
			if lint, err := exec.LookPath("plutil"); err == nil {
				path := filepath.Join(t.TempDir(), "x.plist")
				os.WriteFile(path, []byte(body), 0o644)
				if out, err := schedTool(lint, "-lint", path); err != nil {
					t.Errorf("plutil: %s", out)
				}
			}
		case "linux":
			if len(plan.files) != 2 || !strings.Contains(plan.files[1].body, "OnUnitActiveSec=21600") || !strings.Contains(plan.files[0].body, "Type=oneshot") ||
				!strings.Contains(plan.on, "systemctl --user enable --now") {
				t.Errorf("linux: %+v", plan)
			}
			if verify, err := exec.LookPath("systemd-analyze"); err == nil && runtime.GOOS == "linux" {
				dir := t.TempDir()
				for _, f := range plan.files {
					os.WriteFile(filepath.Join(dir, filepath.Base(f.path)), []byte(f.body), 0o644)
				}
				out, err := schedTool(verify, "verify", "--user", filepath.Join(dir, filepath.Base(plan.files[1].path)))
				if err != nil && strings.Contains(string(out), filepath.Base(plan.files[0].path)) {
					t.Errorf("systemd-analyze: %s", out)
				}
			}
		case "cron":
			if len(plan.files) != 0 || !strings.HasPrefix(plan.on, "17 */6 * * * ") {
				t.Errorf("cron: %q", plan.on)
			}
		case "windows":
			var task struct {
				XMLName  xml.Name
				Interval string `xml:"Triggers>TimeTrigger>Repetition>Interval"`
				Command  string `xml:"Actions>Exec>Command"`
				Args     string `xml:"Actions>Exec>Arguments"`
			}
			if xml.Unmarshal([]byte(plan.files[0].body), &task) != nil || task.XMLName.Local != "Task" || task.Interval != "PT6H" || task.Command != bin ||
				task.Args != "ruminate run --unattended" || !strings.Contains(plan.on, "schtasks /Create") || !strings.Contains(plan.on, "/XML") {
				t.Errorf("windows: %+v\n%s", task, plan.files[0].body)
			}
		}
	}
	if _, err := schedulePlan("plan9", bin, 6, schedDirs{home: home, config: home}); err == nil {
		t.Error("a system with no scheduler it knows is refused")
	}
	if _, err := schedulePlan("linux", "relative/mcm-hook", 6, schedDirs{home: home, config: home}); err == nil {
		t.Error("a binary path that is not absolute is refused")
	}
	for _, every := range []int{0, 5, 7, 48} {
		if _, err := schedulePlan("cron", bin, every, schedDirs{home: home, config: home}); err == nil {
			t.Errorf("every %d hours is refused: it does not divide a day", every)
		}
	}
}

func TestPrintShowsTheEntryAndTheSettingsAndWritesNothing(t *testing.T) {
	rumSetup(t, "http://127.0.0.1:9", "http://127.0.0.1:9")
	dir := schedDir()
	keyFile := schedKeyFile(t)
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", schedEnvKey)
	root := filepath.Dir(filepath.Dir(dir))
	before := schedFilesUnder(root)
	for _, system := range []string{"darwin", "linux", "cron", "windows"} {
		code, out, errOut := rum(context.Background(), "schedule", "--print", "--os", system, "--every", "12h")
		self, _ := os.Executable()
		if real, err := filepath.EvalSymlinks(self); err == nil {
			self = real
		}
		if code != rumDone || !strings.Contains(out, self) || !strings.Contains(out, "--unattended") || !strings.Contains(out, "ruminate-schedule.json") ||
			!strings.Contains(out, strings.Trim(jsonOf(keyFile), `"`)) || !strings.Contains(out, "http://127.0.0.1:9/v1") {
			t.Fatalf("%s: exit %d: %s%s", system, code, out, errOut)
		}
		if strings.Contains(out+errOut, schedEnvKey) || strings.Contains(out+errOut, rumTestKey) {
			t.Fatalf("%s: a key was printed", system)
		}
	}
	if after := schedFilesUnder(root); strings.Join(after, "\n") != strings.Join(before, "\n") {
		t.Fatalf("print wrote something: %v", after)
	}
}

func TestAKeyThatIsOnlyInTheEnvironmentIsRefusedForASchedule(t *testing.T) {
	rumSetup(t, "http://127.0.0.1:9", "http://127.0.0.1:9")
	dir := schedDir()
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", schedEnvKey)
	for _, how := range []string{"--print", "--install"} {
		code, out, errOut := rum(context.Background(), "schedule", how)
		if code != rumJudgeConf || out != "" || !strings.Contains(errOut, "MCM_RUMINATE_JUDGE_KEY_FILE") || strings.Contains(errOut, schedEnvKey) {
			t.Fatalf("%s: exit %d: %q %q", how, code, out, errOut)
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "ruminate-schedule.json")); err == nil {
		t.Fatal("it was scheduled all the same")
	}
	code, _, errOut := rum(context.Background(), "schedule", "--print", "--judge", "none")
	if code != rumDone {
		t.Fatalf("with no judge there is no key to need: %s", errOut)
	}
}

func TestInstallWritesTheEntryAndTheSettingsOnlyAndRemoveTakesThemBack(t *testing.T) {
	rumSetup(t, "http://127.0.0.1:9", "http://127.0.0.1:9")
	dir := schedDir()
	schedKeyFile(t)
	root := filepath.Dir(filepath.Dir(dir))
	if runtime.GOOS == "darwin" {
		root = filepath.Dir(filepath.Dir(filepath.Dir(dir)))
	}
	before := schedFilesUnder(root)
	code, out, errOut := rum(context.Background(), "schedule", "--install", "--every", "6h", "--questions", "30", "--max-minutes", "5")
	if code != rumDone {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	self, _ := os.Executable()
	plan, err := schedulePlan(runtime.GOOS, self, 6, scheduleDirs())
	if err != nil {
		t.Fatal(err)
	}
	var added []string
	for _, f := range schedFilesUnder(root) {
		if !strings.Contains("\n"+strings.Join(before, "\n")+"\n", "\n"+f+"\n") {
			added = append(added, f)
		}
	}
	if len(added) != len(plan.files)+1 {
		t.Fatalf("install wrote %v", added)
	}
	for _, f := range plan.files {
		if _, err := os.Stat(f.path); err != nil {
			t.Fatalf("%s was not written", f.path)
		}
	}
	if !strings.Contains(out, plan.on[:20]) {
		t.Fatalf("it does not say how to turn it on: %s", out)
	}
	raw, _ := os.ReadFile(filepath.Join(dir, "ruminate-schedule.json"))
	var kept rumSchedule
	if json.Unmarshal(raw, &kept) != nil || kept.EveryHours != 6 || kept.Questions != 30 || kept.MaxMinutes != 5 || kept.Judge != "local" ||
		kept.Settings["RUMINATE_JUDGE_MODEL"] != "fake" || bytes.Contains(raw, []byte("JUDGE_KEY\"")) || bytes.Contains(raw, []byte(rumTestKey)) {
		t.Fatalf("the settings kept: %s", raw)
	}
	os.WriteFile(filepath.Join(dir, "ruminate-state.json"), []byte(`{"outcome":"ran"}`), 0o600)
	code, out, errOut = rum(context.Background(), "schedule", "--remove")
	if code != rumDone || !strings.Contains(out, plan.off[:12]) {
		t.Fatalf("remove: exit %d: %s%s", code, out, errOut)
	}
	state, _ := filepath.Rel(root, filepath.Join(dir, "ruminate-state.json"))
	want := append(append([]string{}, before...), filepath.ToSlash(state))
	sort.Strings(want)
	if got := schedFilesUnder(root); strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("remove left %v", got)
	}
	if code, _, _ := rum(context.Background(), "schedule", "--remove"); code != rumDone {
		t.Fatal("removing what is not there is not a failure")
	}
}

func TestOnACIWindowsRunnerTheTaskSchedulerTakesTheEntry(t *testing.T) {
	if runtime.GOOS != "windows" || os.Getenv("GITHUB_ACTIONS") != "true" {
		t.Skip("only where the machine is thrown away after")
	}
	self, _ := os.Executable()
	plan, err := schedulePlan("windows", self, 6, schedDirs{home: t.TempDir(), config: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	os.MkdirAll(filepath.Dir(plan.files[0].path), 0o755)
	os.WriteFile(plan.files[0].path, []byte(plan.files[0].body), 0o644)
	name := "mcm-hook-test-" + filepath.Base(t.TempDir())
	out, err := schedTool("schtasks", "/Create", "/TN", name, "/XML", plan.files[0].path, "/F")
	if err != nil {
		t.Fatalf("schtasks refused the entry: %s", out)
	}
	schedTool("schtasks", "/Delete", "/TN", name, "/F")
}

func TestTheScheduleCodeStartsNoProgram(t *testing.T) {
	raw, err := os.ReadFile("schedule.go")
	if err != nil || bytes.Contains(raw, []byte(`"os/exec"`)) {
		t.Fatalf("schedule.go must not run the system's scheduler: %v", err)
	}
}

func TestAnUnattendedRunSaysNothingKeepsAStateLineAndStatusReadsIt(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2)})
	judge := newRumJudge(t, func(n int, _ string, _ http.ResponseWriter, _ *http.Request) string {
		return []string{"YES", "NO"}[n-1]
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	dir := schedDir()
	schedKeyFile(t)
	if code, _, errOut := rum(context.Background(), "schedule", "--install"); code != rumDone {
		t.Fatal(errOut)
	}
	for _, name := range []string{"URL", "MODEL", "KEY_FILE"} {
		t.Setenv("MCM_RUMINATE_JUDGE_"+name, "")
	}
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", schedEnvKey)
	at := schedClock(t, time.Date(2026, 12, 21, 5, 0, 0, 0, time.UTC))
	code, out, errOut := rum(context.Background(), "run", "--unattended")
	if code != rumDone || out != "" || errOut != "" {
		t.Fatalf("exit %d, said %q %q", code, out, errOut)
	}
	if all := judge.everything(); !strings.Contains(all, "Bearer "+rumTestKey) || strings.Contains(all, schedEnvKey) {
		t.Fatal("the key must come from the file the schedule names, never the environment")
	}
	s := schedState(t, dir)
	if s.Outcome != "ran" || s.Asked != 2 || s.Yes != 1 || s.Written != 1 || s.Related != 1 || s.RunID != rumTestRun || s.At != "2026-12-21T05:00:00Z" ||
		s.Problem != "" || s.LastRan != s.At {
		t.Fatalf("state: %+v", s)
	}
	var page bytes.Buffer
	statusTo(&page, nil)
	if !strings.Contains(page.String(), "scheduled rumination: last ran 2026-12-21T05:00:00Z, asked 2, wrote 1 fixes and 1 related links") {
		t.Fatalf("status does not show it:\n%s", page.String())
	}
	page.Reset()
	statusTo(&page, []string{"--json"})
	var doc struct {
		Ruminate *rumState `json:"ruminate"`
	}
	if json.Unmarshal(page.Bytes(), &doc) != nil || doc.Ruminate == nil || doc.Ruminate.Asked != 2 {
		t.Fatalf("status --json: %s", page.String())
	}
	*at = at.Add(13 * time.Hour)
	page.Reset()
	statusTo(&page, nil)
	if !strings.Contains(page.String(), "has not fired since 2026-12-21T05:00:00Z, though it is scheduled every 6 hours") {
		t.Fatalf("a schedule that stopped firing is not said:\n%s", page.String())
	}
}

func TestAnUnattendedRunStopsAtItsQuestionsAndAtItsMinutes(t *testing.T) {
	batch := []rumQuestion{q(1, 1), q(2, 2), q(3, 3), q(4, 4), q(5, 5)}
	for _, c := range []struct {
		flags []string
		step  time.Duration
		asked int
		why   string
	}{
		{[]string{"--questions", "2"}, 0, 2, "questions"},
		{[]string{"--max-minutes", "10"}, 6 * time.Minute, 2, "time"},
		{nil, 4 * time.Minute, 3, "time"},
		{nil, 0, 5, ""},
	} {
		server := newRumFake(t, batch)
		at := schedClock(t, time.Date(2026, 12, 21, 5, 0, 0, 0, time.UTC))
		judge := newRumJudge(t, func(int, string, http.ResponseWriter, *http.Request) string {
			*at = at.Add(c.step)
			return "NO"
		})
		rumSetup(t, server.srv.URL, judge.srv.URL)
		dir := schedDir()
		code, out, errOut := rum(context.Background(), append([]string{"run", "--unattended"}, c.flags...)...)
		s := schedState(t, dir)
		if code != rumDone || out+errOut != "" || s.Asked != c.asked || s.Stopped != c.why || s.Outcome != "ran" {
			t.Fatalf("%v: exit %d, %q, state %+v", c.flags, code, out+errOut, s)
		}
		if posted := server.named("ruminate_answers"); len(posted) != 1 || len(posted[0].args["answers"].([]any)) != c.asked || len(server.named("ruminate_marks")) != 1 {
			t.Fatalf("%v: what was answered is stored and the pass runs: %s", c.flags, server.order())
		}
	}
}

func TestAProblemIsSaidOnceThenCountedAndClearedByAGoodRun(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)}, []rumQuestion{q(2, 2)}, []rumQuestion{q(3, 3)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	dir := schedDir()
	at := schedClock(t, time.Date(2026, 12, 21, 5, 0, 0, 0, time.UTC))
	t.Setenv("MCM_SERVER_URL", "")
	code, out, errOut := rum(context.Background(), "run", "--unattended")
	if code != rumServer || out != "" || strings.Count(errOut, "\n") != 1 || !strings.Contains(errOut, "mcm-hook pair") {
		t.Fatalf("first: exit %d: %q %q", code, out, errOut)
	}
	for i := 0; i < 2; i++ {
		*at = at.Add(6 * time.Hour)
		if code, out, errOut := rum(context.Background(), "run", "--unattended"); code != rumDone || out+errOut != "" {
			t.Fatalf("the same problem again is not said again: exit %d: %q", code, out+errOut)
		}
	}
	s := schedState(t, dir)
	if s.Outcome != "refused" || s.Problem != "no_server" || s.ProblemCount != 3 || s.ProblemSince != "2026-12-21T05:00:00Z" || s.At != "2026-12-21T17:00:00Z" {
		t.Fatalf("state: %+v", s)
	}
	var page bytes.Buffer
	statusTo(&page, nil)
	if !strings.Contains(page.String(), "scheduled rumination: could not run 3 times since 2026-12-21T05:00:00Z") {
		t.Fatalf("status:\n%s", page.String())
	}

	t.Setenv("MCM_SERVER_URL", server.srv.URL)
	t.Setenv("MCM_RUMINATE_JUDGE_URL", "http://127.0.0.1:9/v1")
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1")
	code, out, errOut = rum(context.Background(), "run", "--unattended")
	if s = schedState(t, dir); code != rumJudgeFailed || out != "" || strings.Count(errOut, "\n") != 1 || s.Problem != "judge_failed" || s.ProblemCount != 1 {
		t.Fatalf("another problem is said: exit %d: %q, %+v", code, errOut, s)
	}
	code, _, errOut = rum(context.Background(), "run", "--unattended")
	if s = schedState(t, dir); code != rumDone || errOut != "" || s.Problem != "judge_failed" || s.ProblemCount != 2 {
		t.Fatalf("and then counted: exit %d: %q, %+v", code, errOut, s)
	}

	t.Setenv("MCM_RUMINATE_JUDGE_URL", judge.srv.URL+"/v1")
	code, out, errOut = rum(context.Background(), "run", "--unattended")
	if s = schedState(t, dir); code != rumDone || out+errOut != "" || s.Outcome != "ran" || s.Problem != "" || s.ProblemCount != 0 {
		t.Fatalf("a good run clears it: exit %d: %q, %+v", code, errOut, s)
	}
}

func TestAnotherRunHoldingTheLockIsNotAProblem(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	dir := schedDir()
	lock, _ := rumLockPath()
	release, err := takeRunLock(lock)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	code, out, errOut := rum(context.Background(), "run", "--unattended")
	s := schedState(t, dir)
	if code != rumDone || out+errOut != "" || s.Outcome != "busy" || s.Problem != "" || server.order() != "" {
		t.Fatalf("exit %d: %q, %+v", code, out+errOut, s)
	}
}

func TestStatusSaysNothingOfRuminationThatWasNeverScheduled(t *testing.T) {
	scratchHome(t)
	var page bytes.Buffer
	statusTo(&page, nil)
	if strings.Contains(page.String(), "rumination") {
		t.Fatalf("status:\n%s", page.String())
	}
}
