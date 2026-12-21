package main

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

// #404: on a CI runner, which is thrown away after, this system's own scheduler checks the entry and fires it.
// Neither test skips there: scripts/ci_ran.py fails the job when one did not pass.

const schedLiveWait = 150 * time.Second

func onRunner() bool { return os.Getenv("GITHUB_ACTIONS") == "true" }

// schedLine runs one printed line as its reader would, through the system's shell, with an end.
func schedLine(scratch, line string, env []string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	name, args := "sh", []string{"-c", line}
	if runtime.GOOS == "windows" {
		file := filepath.Join(scratch, "line.cmd")
		os.WriteFile(file, []byte("@echo off\r\n"+line+"\r\n"), 0o644)
		name, args = "cmd", []string{"/C", file}
	}
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.WaitDelay = time.Second
	cmd.Env = env
	out, err := cmd.CombinedOutput()
	return strings.TrimSpace(string(out)), err
}

func schedWritten(t *testing.T, plan schedPlan) {
	t.Helper()
	for _, f := range plan.files {
		os.MkdirAll(filepath.Dir(f.path), 0o755)
		if err := os.WriteFile(f.path, []byte(f.body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

func TestOnACIRunnerTheSystemsOwnCheckerTakesTheEntry(t *testing.T) {
	if !onRunner() {
		t.Skip("only on a CI runner, where it must run: the job fails if this did not pass")
	}
	self, _ := os.Executable()
	if real, err := filepath.EvalSymlinks(self); err == nil {
		self = real
	}
	root := t.TempDir()
	plan, err := schedulePlan(runtime.GOOS, self, 6, schedDirs{home: root, config: filepath.Join(root, "cfg"), uid: strconv.Itoa(os.Getuid())})
	if err != nil {
		t.Fatal(err)
	}
	schedWritten(t, plan)
	switch runtime.GOOS {
	case "darwin":
		out, err := schedTool("plutil", "-lint", plan.files[0].path)
		if err != nil {
			t.Fatalf("plutil -lint did not take the plist: %v: %s", err, out)
		}
		t.Logf("CHECKED by plutil -lint: %s", strings.TrimSpace(string(out)))
	case "linux":
		out, err := schedTool("systemd-analyze", "verify", "--user", plan.files[1].path)
		if err != nil {
			t.Fatalf("systemd-analyze verify did not take the units: %v: %s", err, out)
		}
		t.Logf("CHECKED by systemd-analyze verify --user: exit 0 %s", strings.TrimSpace(string(out)))
	case "windows":
		name := "mcm-hook-test-" + filepath.Base(root)
		if out, err := schedTool("schtasks", "/Create", "/TN", name, "/XML", plan.files[0].path, "/F"); err != nil {
			t.Fatalf("schtasks /Create did not take the entry: %v: %s", err, out)
		}
		kept, err := schedTool("schtasks", "/Query", "/TN", name, "/XML")
		schedTool("schtasks", "/Delete", "/TN", name, "/F")
		if err != nil || !strings.Contains(string(kept), "--unattended") {
			t.Fatalf("Task Scheduler does not hold the entry it took: %v: %s", err, kept)
		}
		if out, err := schedTool("schtasks", "/Query", "/TN", name); err == nil {
			t.Fatalf("the task is still there after /Delete: %s", out)
		}
		t.Log("CHECKED by schtasks /Create /XML, /Query, /Delete")
	default:
		t.Fatalf("no scheduler is known for %s, so nothing checked the entry", runtime.GOOS)
	}
}

// schedSeen is what the scheduler says of the entry, for a firing that never came.
func schedSeen(scratch string, uid string) string {
	var lines []string
	switch runtime.GOOS {
	case "darwin":
		lines = []string{"launchctl print gui/" + uid + "/" + schedLabel}
	case "linux":
		lines = []string{"systemctl --user status " + schedUnit + ".timer " + schedUnit + ".service", "systemctl --user list-timers --all",
			"journalctl --user -n 30 --no-pager"}
	case "windows":
		lines = []string{`schtasks /Query /TN "` + schedTask + `" /V /FO LIST`}
	}
	var b strings.Builder
	for _, line := range lines {
		out, err := schedLine(scratch, line, nil)
		b.WriteString("$ " + line + "\n" + out + "\n")
		if err != nil {
			b.WriteString("(" + err.Error() + ")\n")
		}
	}
	return b.String()
}

func TestOnACIRunnerTheSchedulerFiresARunAndRemoveLeavesNothing(t *testing.T) {
	if !onRunner() || os.Getenv("SCHEDULER_FIRES_HERE") != "yes" {
		t.Skip("only in the CI step that asks for it, where it must run: it writes into this user's own scheduler")
	}
	me, err := user.Current()
	if err != nil || me.HomeDir == "" {
		t.Fatalf("this runner's own home is not known: %v", err)
	}
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2)})
	judge := newRumJudge(t, func(n int, _ string, _ http.ResponseWriter, _ *http.Request) string {
		return []string{"YES", "NO"}[(n-1)%2]
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv("MCM_SERVER_URL", "")
	t.Setenv("HOME", me.HomeDir)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(me.HomeDir, ".config"))
	t.Setenv("APPDATA", filepath.Join(me.HomeDir, "AppData", "Roaming"))
	if runtime.GOOS == "linux" && os.Getenv("XDG_RUNTIME_DIR") == "" {
		t.Setenv("XDG_RUNTIME_DIR", "/run/user/"+me.Uid)
	}
	schedKeyFile(t)
	scratch := t.TempDir()
	dir := schedDir()
	bin := filepath.Join(scratch, "mcm-hook")
	if runtime.GOOS == "windows" {
		bin += ".exe"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	build := exec.CommandContext(ctx, "go", "build", "-o", bin, ".")
	build.WaitDelay = time.Second
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("the program was not built: %v: %s", err, out)
	}
	oldHour, oldSelf := schedHour, schedSelf
	schedHour, schedSelf = 10, func() (string, error) { return bin, nil }
	t.Cleanup(func() { schedHour, schedSelf = oldHour, oldSelf })
	plan, err := schedulePlan(runtime.GOOS, bin, 1, scheduleDirs())
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range append([]string{dir}, plan.files[0].path, plan.files[len(plan.files)-1].path) {
		if _, err := os.Lstat(path); err == nil {
			t.Fatalf("%s is on this machine already; this test runs only where nothing of the kind is", path)
		}
	}
	t.Cleanup(func() {
		schedLine(scratch, plan.off, nil)
		for _, f := range plan.files {
			os.Remove(f.path)
		}
		os.RemoveAll(dir)
	})
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "server.json"), []byte(jsonOf(map[string]string{"url": server.srv.URL})), 0o600); err != nil {
		t.Fatal(err)
	}
	if code, _, errOut := rum(context.Background(), "schedule", "--install", "--every", "1h", "--questions", "5", "--max-minutes", "1"); code != rumDone {
		t.Fatalf("install: exit %d: %s", code, errOut)
	}
	how, fired := "its own timer after `"+plan.on+"`", true
	if runtime.GOOS == "darwin" {
		how = "StartInterval " + strconv.Itoa(schedHour) + " s after `" + plan.on + "`"
	}
	if runtime.GOOS == "linux" {
		var out string
		for end := time.Now().Add(30 * time.Second); ; time.Sleep(time.Second) {
			if out, err = schedLine(scratch, "systemctl --user show-environment", nil); err == nil || time.Now().After(end) {
				break
			}
		}
		if err != nil {
			fired = false
			t.Logf("NOT FIRED by systemd: this runner has no systemd user session (%v: %s). The units are verified and the ExecStart line run directly instead.", err, out)
		}
	}
	if fired {
		if out, err := schedLine(scratch, plan.on, nil); err != nil {
			t.Fatalf("`%s` failed: %v: %s\n%s", plan.on, err, out, schedSeen(scratch, me.Uid))
		}
		if runtime.GOOS == "windows" {
			run := `schtasks /Run /TN "` + schedTask + `"`
			if out, err := schedLine(scratch, run, nil); err != nil {
				t.Fatalf("`%s` failed: %v: %s", run, err, out)
			}
			how = "`" + run + "` after `" + plan.on + "`"
		}
	} else {
		if out, err := schedTool("systemd-analyze", "verify", "--user", plan.files[1].path); err != nil {
			t.Fatalf("systemd-analyze verify: %v: %s", err, out)
		}
		line := ""
		for _, l := range strings.Split(plan.files[0].body, "\n") {
			if strings.HasPrefix(l, "ExecStart=") {
				line = strings.TrimPrefix(l, "ExecStart=")
			}
		}
		if out, err := schedLine(scratch, line, []string{"HOME=" + me.HomeDir, "PATH=" + os.Getenv("PATH")}); err != nil || line == "" {
			t.Fatalf("the ExecStart line %q: %v: %s", line, err, out)
		}
	}
	var s rumState
	var raw []byte
	for end := time.Now().Add(schedLiveWait); ; time.Sleep(250 * time.Millisecond) {
		raw, _ = os.ReadFile(filepath.Join(dir, "ruminate-state.json"))
		if json.Unmarshal(raw, &s) == nil && s.Outcome == "ran" && s.Asked == 2 {
			break
		}
		if time.Now().After(end) {
			t.Fatalf("no run wrote its state line within %s; the file holds %q, the server saw %q\n%s", schedLiveWait, raw, server.order(), schedSeen(scratch, me.Uid))
		}
	}
	if s.Yes != 1 || s.Written != 1 || !strings.Contains(judge.everything(), "Bearer "+rumTestKey) {
		t.Fatalf("the run that fired is not the run that was scheduled: %s", raw)
	}
	if fired {
		t.Logf("FIRED on %s by %s: %s", runtime.GOOS, how, strings.TrimSpace(string(raw)))
		if out, err := schedLine(scratch, plan.off, nil); err != nil {
			t.Fatalf("`%s` failed: %v: %s", plan.off, err, out)
		}
	}
	if code, _, errOut := rum(context.Background(), "schedule", "--remove"); code != rumDone {
		t.Fatalf("remove: exit %d: %s", code, errOut)
	}
	for _, f := range plan.files {
		if _, err := os.Lstat(f.path); !os.IsNotExist(err) {
			t.Errorf("%s is still there after --remove", f.path)
		}
	}
	left := schedFilesUnder(dir)
	for _, name := range left {
		if name != "server.json" && name != "ruminate-state.json" && name != "ruminate.lock" {
			t.Errorf("--remove left %s", name)
		}
	}
	if fired {
		gone := map[string]string{"darwin": "launchctl print gui/" + me.Uid + "/" + schedLabel, "linux": "systemctl --user daemon-reload && systemctl --user cat " + schedUnit + ".timer",
			"windows": `schtasks /Query /TN "` + schedTask + `"`}[runtime.GOOS]
		if out, err := schedLine(scratch, gone, nil); err == nil {
			t.Errorf("the scheduler still holds the entry: `%s` says %s", gone, out)
		}
	}
	alive := func() string {
		if runtime.GOOS == "windows" {
			out, _ := schedTool("tasklist", "/FI", "IMAGENAME eq "+filepath.Base(bin), "/NH")
			if strings.Contains(string(out), filepath.Base(bin)) {
				return string(out)
			}
			return ""
		}
		out, _ := schedTool("pgrep", "-f", bin)
		return strings.TrimSpace(string(out))
	}
	for end := time.Now().Add(15 * time.Second); alive() != ""; time.Sleep(500 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("a run outlives the entry that started it: %s", alive())
		}
	}
	t.Logf("AFTER --remove: no entry file, no entry in the scheduler, no run alive; left beside the server file: %v", left)
}
