package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

type dialRow struct {
	URL      string              `json:"url"`
	Mode     string              `json:"mode"`
	Declared string              `json:"declared"`
	Key      bool                `json:"key"`
	Plain    bool                `json:"plain"`
	Resolves map[string][]string `json:"resolves"`
	Why      string              `json:"why"`
	Dial     []string            `json:"dial"`
	Noted    bool                `json:"noted"`
}

var realResolve = judgeResolve

// resolveAs makes the resolver know only these names; rumSetup puts the real one back.
func resolveAs(names map[string][]string) {
	judgeResolve = func(_ context.Context, host string) ([]string, error) {
		found, ok := names[host]
		if !ok {
			return nil, errors.New("no such host")
		}
		return found, nil
	}
}

// dialRecorder lands every connection on the recorder and keeps the address each was made to.
type dialRecorder struct {
	mu     sync.Mutex
	dialed []string
}

func (d *dialRecorder) to(judge *rumJudgeFake) {
	judgeDial = func(ctx context.Context, network, addr string) (net.Conn, error) {
		d.mu.Lock()
		d.dialed = append(d.dialed, addr)
		d.mu.Unlock()
		return (&net.Dialer{}).DialContext(ctx, network, judge.srv.Listener.Addr().String())
	}
}

func (d *dialRecorder) seen() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return append([]string(nil), d.dialed...)
}

func portOf(raw string) string {
	if u, err := url.Parse(raw); err == nil && u.Port() != "" {
		return u.Port()
	}
	return "80"
}

func TestWhereAJudgeIsDialledIsByTheTableThePythonJudgeIsHeldTo(t *testing.T) {
	for i, row := range loadJudgeTable(t).Dials {
		t.Run(fmt.Sprintf("%d %s %s %s", i, row.Mode, row.URL, row.Why), func(t *testing.T) {
			server := newRumFake(t, []rumQuestion{q(1, 1)})
			judge := newRumJudge(t, nil)
			rumSetup(t, server.srv.URL, "")
			t.Setenv("MCM_RUMINATE_JUDGE_URL", row.URL)
			t.Setenv("MCM_RUMINATE_JUDGE_MODEL", "fake")
			t.Setenv("MCM_RUMINATE_JUDGE_LOCAL_HOSTS", row.Declared)
			if row.Key {
				t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
			}
			if row.Plain {
				t.Setenv("MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP", "1")
			}
			resolveAs(row.Resolves)
			var dials dialRecorder
			dials.to(judge)
			j, err := makeJudge(row.Mode)
			if row.Why != "" {
				var refused *judgeRefusal
				if !errors.As(err, &refused) || refused.why != row.Why || strings.Contains(refused.text, rumTestKey) {
					t.Fatalf("refused %v, the table says %s", err, row.Why)
				}
				for _, command := range []string{"run", "report"} {
					code, out, errOut := rum(context.Background(), command, "--judge", row.Mode)
					if code != rumJudgeConf || out != "" || strings.Contains(errOut, rumTestKey) {
						t.Fatalf("%s: exit %d: %s%s", command, code, out, errOut)
					}
				}
				if server.order() != "" || judge.conns != 0 || judge.everything() != "" || len(dials.seen()) != 0 {
					t.Fatalf("something was sent for a judge that was refused: server %q, judge connections %d, dialled %v", server.order(), judge.conns, dials.seen())
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			var at []string
			for _, a := range j.dialAt {
				at = append(at, a.String())
			}
			if strings.Join(at, " ") != strings.Join(row.Dial, " ") || j.noted != row.Noted {
				t.Fatalf("dialled at %v noted %v, the table says %v %v", at, j.noted, row.Dial, row.Noted)
			}
			if strings.HasPrefix(strings.ToLower(row.URL), "https") {
				return
			}
			code, _, errOut := rum(context.Background(), "run", "--judge", row.Mode)
			if code != rumDone || !strings.Contains(judge.everything(), "p1") {
				t.Fatalf("exit %d: %s", code, errOut)
			}
			if strings.Contains(errOut, "MCM_RUMINATE_JUDGE_LOCAL_HOSTS") != row.Noted || strings.Contains(errOut, rumTestKey) {
				t.Fatalf("said: %s", errOut)
			}
			seen := dials.seen()
			if row.Dial != nil && (len(seen) == 0 || seen[0] != net.JoinHostPort(row.Dial[0], portOf(row.URL))) {
				t.Fatalf("connected to %v, the table says %s", seen, row.Dial[0])
			}
			sent := judge.everything()
			if !strings.Contains(strings.ToLower(sent), "\r\nhost: "+strings.ToLower(strings.SplitN(row.URL, "/", 4)[2])+"\r\n") {
				t.Fatalf("the request did not keep the host it was addressed to: %.300s", sent)
			}
			if strings.Contains(sent, "Authorization: Bearer "+rumTestKey+"\r\n") != row.Key {
				t.Fatal("the key was not sent exactly when there is one")
			}
		})
	}
}

func TestANameThatWasLocalWhenCheckedAndIsNotWhenDialledIsSentNothing(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)}, []rumQuestion{q(2, 2)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, "http://judge.lan:8080")
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1")
	asked := 0
	judgeResolve = func(context.Context, string) ([]string, error) {
		asked++
		if asked == 1 {
			return []string{"192.168.1.7"}, nil
		}
		return []string{"203.0.113.9"}, nil
	}
	var dials dialRecorder
	dials.to(judge)
	code, _, errOut := rum(context.Background(), "run")
	if code != rumJudgeFailed || !strings.Contains(errOut, "203.0.113.9") {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if asked < 2 || len(dials.seen()) != 0 || judge.conns != 0 || judge.everything() != "" {
		t.Fatalf("resolved %d times, dialled %v, judge connections %d", asked, dials.seen(), judge.conns)
	}
	if got := verdicts(server.named("ruminate_answers")[0]); got != "rule#1>error#1=failed" {
		t.Fatalf("posted %q", got)
	}
}

func TestAKeyIsNotSentInClearToANameThatMovedOffThisMachine(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, "http://gateway.lan:4000")
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1")
	asked := 0
	judgeResolve = func(context.Context, string) ([]string, error) {
		asked++
		if asked == 1 {
			return []string{"127.0.0.1"}, nil
		}
		return []string{"192.168.1.4"}, nil
	}
	var dials dialRecorder
	dials.to(judge)
	code, out, errOut := rum(context.Background(), "run")
	if code != rumJudgeFailed || !strings.Contains(errOut, "in clear") || strings.Contains(out+errOut, rumTestKey) {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if len(dials.seen()) != 0 || judge.conns != 0 {
		t.Fatalf("dialled %v", dials.seen())
	}
}

func TestTheRefusalOfAKeyOverPlainHTTPNamesEveryWayOut(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	rumSetup(t, server.srv.URL, "http://192.168.1.20:4000")
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
	code, _, errOut := rum(context.Background(), "run")
	for _, want := range []string{"https", "MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1", "unset MCM_RUMINATE_JUDGE_KEY", "Nothing was asked of the server"} {
		if !strings.Contains(errOut, want) {
			t.Errorf("the refusal does not say %q: %s", want, errOut)
		}
	}
	if code != rumJudgeConf || strings.Contains(errOut, rumTestKey) || server.order() != "" {
		t.Fatalf("exit %d, server %q", code, server.order())
	}
}

func TestTheSecondAddressIsTriedWhenTheFirstDoesNotAnswer(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, "http://two.lan:8080")
	resolveAs(map[string][]string{"two.lan": {"10.0.0.1", "10.0.0.2"}})
	var dialed []string
	judgeDial = func(ctx context.Context, network, addr string) (net.Conn, error) {
		dialed = append(dialed, addr)
		if addr == "10.0.0.1:8080" {
			return nil, errors.New("down")
		}
		return (&net.Dialer{}).DialContext(ctx, network, judge.srv.Listener.Addr().String())
	}
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone || strings.Join(dialed, " ") != "10.0.0.1:8080 10.0.0.2:8080" {
		t.Fatalf("exit %d, dialled %v: %s", code, dialed, errOut)
	}
}

func TestTheRealResolverAndDialerReachAJudgeOnThisMachine(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	_, port, _ := net.SplitHostPort(judge.srv.Listener.Addr().String())
	rumSetup(t, server.srv.URL, "http://127.0.0.1:"+port)
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone || !strings.Contains(judge.everything(), "Bearer "+rumTestKey) {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if found, err := realResolve(context.Background(), "localhost"); err != nil || len(found) == 0 {
		t.Fatalf("the real resolver does not know localhost: %v", err)
	}
}

func TestEveryWaitAfterAFailureIsPositiveAndAtMostTheCap(t *testing.T) {
	old := rumBackoff
	defer func() { rumBackoff = old }()
	for _, step := range []time.Duration{time.Nanosecond, time.Millisecond, time.Second, time.Minute} {
		rumBackoff = step
		last := time.Duration(0)
		for streak := -3; streak <= 20000; streak++ {
			wait := rumWait(streak)
			if wait <= 0 || wait > rumBackoffMax {
				t.Fatalf("step %v, failure %d: wait %v", step, streak, wait)
			}
			if streak > 1 && wait < last {
				t.Fatalf("step %v, failure %d: wait %v after %v", step, streak, wait, last)
			}
			last = wait
		}
	}
	rumBackoff = time.Second
	if rumWait(1) != time.Second || rumWait(2) != 2*time.Second || rumWait(5) != 16*time.Second || rumWait(6) != rumBackoffMax {
		t.Fatal("the wait does not double from one second up to the cap")
	}
}

func TestTheFailuresAllowedInARowHaveACeilingAndEveryWaitOfSuchARunIsSane(t *testing.T) {
	var batches [][]rumQuestion
	for b := 0; b < 6; b++ {
		var one []rumQuestion
		for i := 1; i <= 25; i++ {
			one = append(one, q(b*25+i, b*25+i))
		}
		batches = append(batches, one)
	}
	server := newRumFake(t, batches...)
	judge := newRumJudge(t, func(_ int, _ string, w http.ResponseWriter, _ *http.Request) string {
		http.Error(w, "down", http.StatusBadGateway)
		return ""
	})
	slept := rumSetup(t, server.srv.URL, judge.srv.URL)
	rumBackoff = time.Second
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1000")
	code, _, errOut := rum(context.Background(), "run", "--batch", "25")
	if code != rumJudgeFailed || len(judge.asked()) != rumFailuresMax {
		t.Fatalf("exit %d after %d questions, the ceiling is %d: %s", code, len(judge.asked()), rumFailuresMax, errOut)
	}
	if len(*slept) != rumFailuresMax-1 {
		t.Fatalf("%d waits", len(*slept))
	}
	for i, wait := range *slept {
		if wait <= 0 || wait > rumBackoffMax {
			t.Fatalf("failure %d: wait %v", i+1, wait)
		}
	}
}

func noHome(t *testing.T) string {
	t.Helper()
	shared := t.TempDir()
	for _, name := range []string{"HOME", "XDG_CONFIG_HOME", "APPDATA", "AppData", "home"} {
		t.Setenv(name, "")
	}
	t.Setenv("TMPDIR", shared)
	t.Setenv("TMP", shared)
	t.Setenv("TEMP", shared)
	return shared
}

func TestWithNoConfigDirectoryTheRunRefusesAndPutsNoLockAnywhereShared(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	shared := noHome(t)
	target := filepath.Join(t.TempDir(), "someone-elses-file")
	os.MkdirAll(filepath.Join(shared, "mcm-hook"), 0o700)
	planted := os.Symlink(target, filepath.Join(shared, "mcm-hook", "ruminate.lock")) == nil
	code, out, errOut := rum(context.Background(), "run")
	if code != rumNoLock || out != "" || !strings.Contains(errOut, "no config directory") || strings.Contains(errOut, "another run") {
		t.Fatalf("exit %d: %s%s", code, out, errOut)
	}
	if server.order() != "" || len(judge.asked()) != 0 {
		t.Fatalf("something was asked: %q", server.order())
	}
	if _, err := os.Lstat(target); err == nil {
		t.Fatal("the file a planted link pointed at was made")
	}
	left, _ := os.ReadDir(filepath.Join(shared, "mcm-hook"))
	if len(left) > 1 || (len(left) == 1 && !planted) {
		t.Fatalf("something was written in the shared directory: %v", left)
	}
}

func TestALockThatIsALinkIsNotFollowedAndIsNotCalledAnotherRun(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	path, err := rumLockPath()
	if err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(t.TempDir(), "someone-elses-file")
	if err := os.Symlink(target, path); err != nil {
		t.Skip("this account may not make links: ", err)
	}
	code, _, errOut := rum(context.Background(), "run")
	if code != rumNoLock || !strings.Contains(errOut, "cannot be taken") || strings.Contains(errOut, "another run on this machine holds") {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if _, err := os.Lstat(target); err == nil {
		t.Fatal("the file the link pointed at was made")
	}
	if server.order() != "" || len(judge.asked()) != 0 {
		t.Fatalf("something was asked: %q", server.order())
	}
}

func TestALockThatCannotBeOpenedHasItsOwnCodeAndIsNotCalledAnotherRun(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	path, err := rumLockPath()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	code, _, errOut := rum(context.Background(), "run")
	if code != rumNoLock || code == rumBusy || !strings.Contains(errOut, "cannot be taken") || !strings.Contains(errOut, "No other run is known to hold it") {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if server.order() != "" || len(judge.asked()) != 0 {
		t.Fatalf("something was asked: %q", server.order())
	}
	os.Remove(path)
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
		t.Fatalf("with the way clear: exit %d: %s", code, errOut)
	}
}

// TestHelperProcess is the other process of the tests below; it does nothing when run as a test.
func TestHelperProcess(t *testing.T) {
	switch os.Getenv("MCM_TEST_HELPER") {
	case "lock":
		release, err := takeRunLock(os.Getenv("MCM_TEST_LOCK"))
		switch {
		case err == errLockHeld:
			fmt.Println("busy")
			os.Exit(0)
		case err != nil:
			fmt.Println("failed:", err)
			os.Exit(0)
		}
		fmt.Println("held")
		bufio.NewReader(os.Stdin).ReadString('\n')
		if os.Getenv("MCM_TEST_LOCK_RELEASE") != "" {
			release()
			fmt.Println("released")
			bufio.NewReader(os.Stdin).ReadString('\n')
		}
		os.Exit(0)
	case "proxy":
		judgeAt := os.Getenv("MCM_TEST_JUDGE_AT")
		resolveAs(map[string][]string{"judge.lan": {"10.1.2.3"}})
		judgeDial = func(ctx context.Context, network, addr string) (net.Conn, error) {
			if addr == "10.1.2.3:8080" || addr == "judge.lan:8080" {
				addr = judgeAt
			}
			return (&net.Dialer{}).DialContext(ctx, network, addr)
		}
		os.Exit(ruminate(context.Background(), rumIO{os.Stdout, os.Stderr}, []string{"run", "--judge", os.Getenv("MCM_TEST_JUDGE_MODE"), "--json"}))
	}
}

type helper struct {
	cmd   *exec.Cmd
	lines *bufio.Reader
	stdin io.WriteCloser
}

func startHelper(t *testing.T, env ...string) *helper {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), hung)
	t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestHelperProcess$")
	cmd.WaitDelay = time.Second
	cmd.Env = append(os.Environ(), env...)
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	h := &helper{cmd, bufio.NewReader(out), in}
	t.Cleanup(func() {
		cancel()
		cmd.Wait()
	})
	return h
}

func (h *helper) line(t *testing.T) string {
	t.Helper()
	got := make(chan string, 1)
	go func() {
		text, _ := h.lines.ReadString('\n')
		got <- strings.TrimSpace(text)
	}()
	select {
	case text := <-got:
		return text
	case <-time.After(60 * time.Second):
		t.Fatal("the helper process said nothing")
		return ""
	}
}

func lockHelper(t *testing.T, path string, more ...string) *helper {
	return startHelper(t, append([]string{"MCM_TEST_HELPER=lock", "MCM_TEST_LOCK=" + path}, more...)...)
}

func TestTheRunLockIsHeldByTheSystemSoAKilledHolderFreesItAndALiveOneIsNeverDisplaced(t *testing.T) {
	path := filepath.Join(t.TempDir(), "ruminate.lock")
	holder := lockHelper(t, path)
	if said := holder.line(t); said != "held" {
		t.Fatalf("the first process: %s", said)
	}
	// Longer than any age at which a lock was ever taken for dead.
	for waited := time.Duration(0); waited < 7*time.Second; waited += 500 * time.Millisecond {
		if release, err := takeRunLock(path); err != errLockHeld {
			if err == nil {
				release()
			}
			t.Fatalf("after %v a live holder lost the lock: %v", waited, err)
		}
		if said := lockHelper(t, path).line(t); said != "busy" {
			t.Fatalf("after %v another process: %s", waited, said)
		}
		time.Sleep(500 * time.Millisecond)
	}
	holder.cmd.Process.Kill()
	holder.cmd.Wait()
	var release func()
	var err error
	for tries := 0; tries < 100; tries++ {
		if release, err = takeRunLock(path); err == nil {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if err != nil {
		t.Fatalf("after the holder was killed the lock stayed taken: %v", err)
	}
	if said := lockHelper(t, path).line(t); said != "busy" {
		t.Fatalf("while this process holds it, another: %s", said)
	}
	release()
	if _, err := os.Stat(path); err != nil {
		t.Fatal("giving the lock back removed its file, which another run may by then hold")
	}
}

func TestGivingTheLockBackNeverTakesItFromTheNextHolder(t *testing.T) {
	path := filepath.Join(t.TempDir(), "ruminate.lock")
	first := lockHelper(t, path, "MCM_TEST_LOCK_RELEASE=1")
	if said := first.line(t); said != "held" {
		t.Fatalf("the first process: %s", said)
	}
	fmt.Fprintln(first.stdin, "go")
	if said := first.line(t); said != "released" {
		t.Fatalf("the first process: %s", said)
	}
	second := lockHelper(t, path)
	if said := second.line(t); said != "held" {
		t.Fatalf("the second process: %s", said)
	}
	first.stdin.Close()
	first.cmd.Wait()
	if said := lockHelper(t, path).line(t); said != "busy" {
		t.Fatalf("the first process ending let a third in beside the second: %s", said)
	}
	if _, err := takeRunLock(path); err != errLockHeld {
		t.Fatalf("this process got in beside the second: %v", err)
	}
}

func TestAKeyFileMustBeARegularFileOnlyThisUserCanRead(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	dir := t.TempDir()
	refused := func(name, path, want string) {
		t.Helper()
		t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", path)
		done := make(chan [2]any, 1)
		go func() {
			code, _, errOut := rum(context.Background(), "run")
			done <- [2]any{code, errOut}
		}()
		select {
		case got := <-done:
			errOut := got[1].(string)
			if got[0].(int) != rumJudgeConf || !strings.Contains(errOut, "MCM_RUMINATE_JUDGE_KEY_FILE") || !strings.Contains(errOut, want) || strings.Contains(errOut, rumTestKey) {
				t.Fatalf("%s: exit %v: %s", name, got[0], errOut)
			}
		case <-time.After(30 * time.Second):
			t.Fatalf("%s: the run waited on the key file with no end", name)
		}
		if server.order() != "" || len(judge.asked()) != 0 {
			t.Fatalf("%s: something was asked: %q", name, server.order())
		}
	}
	open := filepath.Join(dir, "open")
	os.WriteFile(open, []byte(rumTestKey+"\n"), 0o600)
	if runtime.GOOS != "windows" {
		for _, mode := range []os.FileMode{0o666, 0o640, 0o604, 0o644} {
			os.Chmod(open, mode)
			refused(fmt.Sprintf("mode %o", mode), open, "other users")
		}
		pipe := filepath.Join(dir, "pipe")
		if err := mkfifo(pipe); err == nil {
			refused("a pipe", pipe, "not a regular file")
		}
	} else if readable, err := othersCanRead(open); err == nil && readable {
		refused("an inherited access list", open, "other users")
	}
	refused("a directory", dir, "")
	large := filepath.Join(dir, "large")
	os.WriteFile(large, []byte(rumTestKey+"\n"+strings.Repeat("x", judgeKeyFileMax)), 0o600)
	makePrivate(large, false)
	refused("a large file", large, "too large")
	makePrivate(open, false)
	t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", open)
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone || !strings.Contains(judge.everything(), "Bearer "+rumTestKey) {
		t.Fatalf("a private key file: exit %d: %s", code, errOut)
	}
	link := filepath.Join(dir, "link")
	if os.Symlink(open, link) == nil {
		t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", link)
		server.batches = [][]rumQuestion{{q(2, 2)}}
		if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
			t.Fatalf("a link to a private key file: exit %d: %s", code, errOut)
		}
	}
}

func TestALocalJudgeGetsItsTrafficAndAProxyFromTheEnvironmentGetsNone(t *testing.T) {
	for _, mode := range []string{"local", "hosted"} {
		t.Run(mode, func(t *testing.T) {
			server := newRumFake(t, []rumQuestion{q(1, 1)})
			judge := newRumJudge(t, nil)
			proxy := newRumJudge(t, nil)
			home := t.TempDir()
			env := []string{"MCM_TEST_HELPER=proxy", "MCM_TEST_JUDGE_MODE=" + mode, "MCM_TEST_JUDGE_AT=" + judge.srv.Listener.Addr().String(),
				"HOME=" + home, "XDG_CONFIG_HOME=" + filepath.Join(home, ".config"), "APPDATA=" + filepath.Join(home, "AppData"),
				"MCM_SERVER_URL=" + server.srv.URL, "MCM_SERVER_FILE=", "MCM_RUMINATE_JUDGE_URL=http://judge.lan:8080/v1", "MCM_RUMINATE_JUDGE_MODEL=fake",
				"MCM_RUMINATE_JUDGE_KEY=", "MCM_RUMINATE_JUDGE_KEY_FILE=", "MCM_RUMINATE_JUDGE_LOCAL_HOSTS=", "MCM_RUMINATE_MAX_FAILURES=1", "MCM_RUMINATE_JUDGE_TIMEOUT=20",
				"NO_PROXY=", "no_proxy="}
			for _, name := range []string{"HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"} {
				env = append(env, name+"="+proxy.srv.URL)
			}
			h := startHelper(t, env...)
			h.stdin.Close()
			h.line(t)
			err := h.cmd.Wait()
			if err != nil {
				t.Fatalf("the run: %v", err)
			}
			viaProxy, direct := proxy.everything(), judge.everything()
			if mode == "local" && (proxy.conns != 0 || viaProxy != "" || !strings.Contains(direct, "p1")) {
				t.Fatalf("local: the proxy got %d connections and %d bytes; the judge got the question: %v", proxy.conns, len(viaProxy), strings.Contains(direct, "p1"))
			}
			// The same harness with a judge that may be proxied, so the silence above means something.
			if mode == "hosted" && (!strings.Contains(viaProxy, "p1") || !strings.Contains(viaProxy, "http://judge.lan:8080/v1/chat/completions") || direct != "") {
				t.Fatalf("hosted: the proxy got %d bytes and the judge %d", len(viaProxy), len(direct))
			}
		})
	}
}

func TestEveryWayOfStoppingIsARealRunWithItsOwnExitCode(t *testing.T) {
	seen := map[int]string{}
	check := func(name string, want int, run func() (int, string)) {
		t.Helper()
		code, errOut := run()
		if code != want {
			t.Errorf("%s: exit %d, want %d: %s", name, code, want, errOut)
		}
		if other, taken := seen[code]; taken {
			t.Errorf("%s and %s both exit %d", name, other, code)
		}
		seen[code] = name
	}
	fresh := func(batches ...[]rumQuestion) (*rumFake, *rumJudgeFake) {
		server := newRumFake(t, batches...)
		judge := newRumJudge(t, nil)
		rumSetup(t, server.srv.URL, judge.srv.URL)
		return server, judge
	}
	plain := func(args ...string) func() (int, string) {
		return func() (int, string) {
			code, _, errOut := rum(context.Background(), args...)
			return code, errOut
		}
	}
	fresh([]rumQuestion{q(1, 1)})
	check("done", 0, plain("run"))
	fresh()
	t.Setenv("MCM_SERVER_URL", "http://127.0.0.1:1")
	t.Setenv("MCM_SERVER_TIMEOUT_S", "2")
	check("the server cannot be reached", 1, plain("run"))
	fresh()
	check("an argument it does not take", 2, plain("run", "--nope"))
	fresh()
	t.Setenv("MCM_RUMINATE_JUDGE_MODEL", "")
	check("judge settings", 3, plain("run"))
	_, judge := fresh([]rumQuestion{q(1, 1)})
	judge.reply = func(_ int, _ string, w http.ResponseWriter, _ *http.Request) string {
		http.Error(w, "down", http.StatusBadGateway)
		return ""
	}
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1")
	check("the judge failed", 4, plain("run"))
	_, judge = fresh([]rumQuestion{q(1, 1), q(2, 2)})
	ctx, cancel := context.WithCancel(context.Background())
	judge.reply = func(int, string, http.ResponseWriter, *http.Request) string {
		cancel()
		return "NO"
	}
	check("stopped on a signal", 5, func() (int, string) {
		code, _, errOut := rum(ctx, "run")
		return code, errOut
	})
	cancel()
	fresh([]rumQuestion{q(1, 1)})
	path, err := rumLockPath()
	if err != nil {
		t.Fatal(err)
	}
	release, err := takeRunLock(path)
	if err != nil {
		t.Fatal(err)
	}
	check("another run", 6, plain("run"))
	release()
	fresh([]rumQuestion{q(1, 1)})
	noHome(t)
	check("the lock cannot be taken", 7, plain("run"))
	if len(seen) != 8 {
		t.Fatalf("eight ways of stopping, %d codes: %v", len(seen), seen)
	}
	for code, want := range map[int]int{rumDone: 0, rumServer: 1, rumUsage: 2, rumJudgeConf: 3, rumJudgeFailed: 4, rumInterrupted: 5, rumBusy: 6, rumNoLock: 7} {
		if code != want {
			t.Errorf("a code moved: %d is now %d", want, code)
		}
	}
}
