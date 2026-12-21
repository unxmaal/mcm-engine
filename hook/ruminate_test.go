package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	rumTestRun = "rum-20261221T000000Z-0a0b0c0d"
	rumTestKey = "sk-planted-419-KEY-do-not-echo"
)

type rumSeen struct {
	name string
	args map[string]any
	dump string
}

// rumFake is a server that speaks the API for the ruminate capabilities and keeps every request whole.
type rumFake struct {
	t       *testing.T
	mu      sync.Mutex
	calls   []rumSeen
	batches [][]rumQuestion
	working map[string]int
	answer  func(n int, w http.ResponseWriter, args map[string]any) bool
	srv     *httptest.Server
}

func newRumFake(t *testing.T, batches ...[]rumQuestion) *rumFake {
	t.Helper()
	f := &rumFake{t: t, batches: batches}
	f.srv = httptest.NewServer(fakeAPI(t, f.serve))
	t.Cleanup(f.srv.Close)
	return f
}

func rumObject(w http.ResponseWriter, body any) {
	raw, _ := json.Marshal(body)
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Mcm-Result", "object")
	w.Write(raw)
}

func (f *rumFake) serve(w http.ResponseWriter, r *http.Request, name string) {
	dump, _ := httputil.DumpRequest(r, true)
	raw, _ := io.ReadAll(r.Body)
	var args map[string]any
	json.Unmarshal(raw, &args)
	f.mu.Lock()
	f.calls = append(f.calls, rumSeen{name, args, string(dump) + string(raw)})
	n := 0
	for _, c := range f.calls {
		if c.name == name {
			n++
		}
	}
	still := f.working[name] > 0
	if still {
		f.working[name]--
	}
	var batch []rumQuestion
	more := false
	if name == "ruminate_questions" && len(f.batches) > 0 && !still {
		batch, f.batches = f.batches[0], f.batches[1:]
		more = len(f.batches) > 0
	}
	answer := f.answer
	f.mu.Unlock()
	if answer != nil && answer(n, w, args) {
		return
	}
	if still {
		rumObject(w, map[string]any{"version": 1, "run_id": rumTestRun, "question_rev": "rev1", "system": "SYSTEM TEXT", "questions": []any{},
			"more": true, "written": 0, "working": map[string]any{"stage": "signatures", "done": n, "of": 9}, "text": "Still working: signatures"})
		return
	}
	run, _ := args["run_id"].(string)
	if run == "" {
		run = rumTestRun
	}
	switch name {
	case "ruminate_questions":
		if batch == nil {
			batch = []rumQuestion{}
		}
		rumObject(w, map[string]any{"version": 1, "run_id": run, "question_rev": "rev1", "system": "SYSTEM TEXT", "questions": batch, "more": more})
	case "ruminate_answers":
		written, recorded := 0, 0
		rows, _ := args["answers"].([]any)
		for _, row := range rows {
			switch row.(map[string]any)["verdict"] {
			case "yes":
				written++
				recorded++
			case "no", "unclear":
				recorded++
			}
		}
		rumObject(w, map[string]any{"run_id": run, "written": written, "recorded": recorded, "refused": map[string]int{}, "text": "taken"})
	case "ruminate_marks":
		rumObject(w, map[string]any{"run_id": run, "written": 1, "waiting": 0, "text": "Run " + run + ": 1 related links written"})
	case "ruminate_report":
		rumObject(w, map[string]any{"question_rev": "same1", "system": "SAME TEXT", "questions": []any{}, "text": "the report"})
	default:
		rumObject(w, map[string]any{"text": name + " says this"})
	}
}

func (f *rumFake) named(name string) []rumSeen {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []rumSeen
	for _, c := range f.calls {
		if c.name == name {
			out = append(out, c)
		}
	}
	return out
}

func (f *rumFake) order() string {
	f.mu.Lock()
	defer f.mu.Unlock()
	names := make([]string, len(f.calls))
	for i, c := range f.calls {
		names[i] = strings.TrimPrefix(c.name, "ruminate_")
	}
	return strings.Join(names, " ")
}

func (f *rumFake) everything() string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var b strings.Builder
	for _, c := range f.calls {
		b.WriteString(c.dump)
	}
	return b.String()
}

// rumJudgeFake is a chat endpoint that keeps every byte it is sent.
type rumJudgeFake struct {
	mu    sync.Mutex
	dumps []string
	users []string
	conns int
	reply func(n int, user string, w http.ResponseWriter, r *http.Request) string
	srv   *httptest.Server
}

func newRumJudge(t *testing.T, reply func(n int, user string, w http.ResponseWriter, r *http.Request) string) *rumJudgeFake {
	t.Helper()
	j := &rumJudgeFake{reply: reply}
	j.srv = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		dump, _ := httputil.DumpRequest(r, true)
		raw, _ := io.ReadAll(r.Body)
		var body struct {
			Messages []judgeMessage `json:"messages"`
		}
		json.Unmarshal(raw, &body)
		user := ""
		if len(body.Messages) == 2 {
			user = body.Messages[1].Content
		}
		j.mu.Lock()
		j.dumps = append(j.dumps, string(dump)+string(raw))
		j.users = append(j.users, user)
		n := len(j.users)
		j.mu.Unlock()
		said := "NO"
		if j.reply != nil {
			said = j.reply(n, user, w, r)
		}
		if said == "" {
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": said}}}})
	}))
	j.srv.Config.ConnState = func(_ net.Conn, s http.ConnState) {
		if s == http.StateNew {
			j.mu.Lock()
			j.conns++
			j.mu.Unlock()
		}
	}
	j.srv.Start()
	t.Cleanup(j.srv.Close)
	return j
}

func (j *rumJudgeFake) asked() []string {
	j.mu.Lock()
	defer j.mu.Unlock()
	return append([]string(nil), j.users...)
}

func (j *rumJudgeFake) everything() string {
	j.mu.Lock()
	defer j.mu.Unlock()
	return strings.Join(j.dumps, "")
}

func rumSetup(t *testing.T, server string, judge string) *[]time.Duration {
	t.Helper()
	scratchHome(t)
	for _, name := range []string{"URL", "MODEL", "KEY", "KEY_FILE", "KEY_PLAIN_HTTP", "TIMEOUT", "MAX_TOKENS", "LOCAL_HOSTS"} {
		t.Setenv("MCM_RUMINATE_JUDGE_"+name, "")
		t.Setenv("CLAUDE_PLUGIN_OPTION_RUMINATE_JUDGE_"+name, "")
	}
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "")
	t.Setenv("MCM_RUMINATE_BATCH", "")
	t.Setenv("MCM_SERVER_TIMEOUT_S", "")
	for _, name := range []string{"HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"} {
		t.Setenv(name, "")
	}
	t.Setenv("MCM_SERVER_URL", server)
	if judge != "" {
		t.Setenv("MCM_RUMINATE_JUDGE_URL", judge+"/v1")
		t.Setenv("MCM_RUMINATE_JUDGE_MODEL", "fake")
	}
	var slept []time.Duration
	oldSleep, oldBackoff, oldResolve := rumSleep, rumBackoff, judgeResolve
	rumSleep = func(_ context.Context, d time.Duration) { slept = append(slept, d) }
	// No test asks the network for a name.
	resolveAs(map[string][]string{"localhost": {"127.0.0.1"}})
	t.Cleanup(func() { rumSleep, rumBackoff, judgeDial, judgeResolve = oldSleep, oldBackoff, nil, oldResolve })
	return &slept
}

func rum(ctx context.Context, args ...string) (int, string, string) {
	var out, errOut bytes.Buffer
	code := ruminate(ctx, rumIO{&out, &errOut}, args)
	return code, out.String(), errOut.String()
}

func q(n int, target int) rumQuestion {
	return rumQuestion{Source: fmt.Sprintf("rule#%d", n), Target: fmt.Sprintf("error#%d", target),
		User: fmt.Sprintf(`{"PROBLEM": "p%d", "NOTE": "n%d <b> & \u00e9"}`, target, n), SourceRev: fmt.Sprintf("s%d", n), TargetRev: fmt.Sprintf("t%d", target)}
}

func verdicts(c rumSeen) string {
	rows, _ := c.args["answers"].([]any)
	parts := make([]string, len(rows))
	for i, row := range rows {
		m := row.(map[string]any)
		parts[i] = fmt.Sprintf("%v>%v=%v", m["source"], m["target"], m["verdict"])
	}
	return strings.Join(parts, " ")
}

type judgeTable struct {
	Dials   []dialRow `json:"dials"`
	Replies []struct {
		Reply   string `json:"reply"`
		Verdict string `json:"verdict"`
	} `json:"replies"`
	Bodies []struct {
		Body    string `json:"body"`
		Verdict string `json:"verdict"`
	} `json:"bodies"`
	URLs []struct {
		URL      string  `json:"url"`
		Host     *string `json:"host"`
		Endpoint *string `json:"endpoint"`
	} `json:"urls"`
	Numbers []struct {
		Text  string   `json:"text"`
		Value *float64 `json:"value"`
	} `json:"numbers"`
}

func loadJudgeTable(t *testing.T) judgeTable {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "judge.json"))
	if err != nil {
		t.Fatal(err)
	}
	var table judgeTable
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Dials) < 70 || len(table.Replies) < 20 || len(table.Bodies) < 20 || len(table.URLs) < 20 || len(table.Numbers) < 15 {
		t.Fatal("the table the Python judge is held to has lost rows")
	}
	return table
}

func TestTheJudgeReadsRepliesAddressesAndNumbersByTheTableThePythonJudgeIsHeldTo(t *testing.T) {
	table := loadJudgeTable(t)
	for _, row := range table.Replies {
		if got := judgeVerdict(row.Reply); got != row.Verdict {
			t.Errorf("reply %q: %s, the table says %s", row.Reply, got, row.Verdict)
		}
	}
	for _, row := range table.URLs {
		endpoint, host, err := judgeAddress(row.URL)
		switch {
		case row.Host == nil && err == nil:
			t.Errorf("address %q was taken as %s", row.URL, host)
		case row.Host != nil && (err != nil || host != *row.Host || endpoint != *row.Endpoint):
			t.Errorf("address %q: %q %q %v, the table says %q %q", row.URL, host, endpoint, err, *row.Host, *row.Endpoint)
		}
	}
	for _, row := range table.Numbers {
		want := -1.0
		if row.Value != nil {
			want = *row.Value
		}
		if got := judgeAmount(row.Text, -1); got != want {
			t.Errorf("number %q: %v, the table says %v", row.Text, got, want)
		}
	}
}

func TestAnEndpointReplyReadsByTheTable(t *testing.T) {
	table := loadJudgeTable(t)
	body := ""
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		io.WriteString(w, body)
	}))
	defer srv.Close()
	rumSetup(t, "http://127.0.0.1:1", srv.URL)
	j, err := makeJudge("local")
	if err != nil {
		t.Fatal(err)
	}
	for _, row := range table.Bodies {
		body = row.Body
		got := "failed"
		if reply, err := j.ask(context.Background(), "s", "u"); err == nil {
			got = judgeVerdict(reply)
		}
		if got != row.Verdict {
			t.Errorf("body %q: %s, the table says %s", row.Body, got, row.Verdict)
		}
	}
}

func TestARunAsksEachQuestionAsTheServerWordedItAndPostsTheAnswersUnderTheRunItWasGiven(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 1)}, []rumQuestion{q(3, 2)})
	judge := newRumJudge(t, func(n int, user string, _ http.ResponseWriter, _ *http.Request) string {
		return []string{"YES", "no.", "<think>yes</think> perhaps"}[n-1]
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "run", "--batch", "2", "--project", "p1")
	if code != rumDone {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if got := server.order(); got != "questions answers questions answers marks" {
		t.Fatalf("calls: %s", got)
	}
	first := server.named("ruminate_questions")[0].args
	if first["judge"] != "local:fake" || first["limit"] != float64(2) || first["project"] != "p1" || first["run_id"] != "" {
		t.Fatalf("first questions call: %v", first)
	}
	if second := server.named("ruminate_questions")[1].args; second["run_id"] != rumTestRun {
		t.Fatalf("the run was not carried: %v", second)
	}
	posts := server.named("ruminate_answers")
	if got := verdicts(posts[0]) + " | " + verdicts(posts[1]); got != "rule#1>error#1=yes rule#2>error#1=no | rule#3>error#2=unclear" {
		t.Fatalf("answers: %s", got)
	}
	for _, p := range posts {
		row := p.args["answers"].([]any)[0].(map[string]any)
		if p.args["run_id"] != rumTestRun || p.args["question_rev"] != "rev1" || p.args["judge"] != "local:fake" || p.args["project"] != "p1" ||
			!strings.HasPrefix(row["source_rev"].(string), "s") || !strings.HasPrefix(row["target_rev"].(string), "t") {
			t.Fatalf("an answers call: %v", p.args)
		}
	}
	if marks := server.named("ruminate_marks")[0].args; marks["run_id"] != rumTestRun || marks["judge"] != "local:fake" || marks["limit"] != float64(0) {
		t.Fatalf("marks: %v", marks)
	}
	if want := []string{q(1, 1).User, q(2, 1).User, q(3, 2).User}; !reflect.DeepEqual(judge.asked(), want) {
		t.Fatalf("the model was sent %q", judge.asked())
	}
	var body map[string]any
	sent := judge.everything()
	json.Unmarshal([]byte(sent[strings.LastIndex(sent, `{"model"`):]), &body)
	msgs, _ := body["messages"].([]any)
	if body["model"] != "fake" || body["temperature"] != float64(0) || body["max_tokens"] != float64(16) || len(msgs) != 2 ||
		msgs[0].(map[string]any)["content"] != "SYSTEM TEXT" || msgs[0].(map[string]any)["role"] != "system" || msgs[1].(map[string]any)["role"] != "user" {
		t.Fatalf("the request to the model: %v", body)
	}
	if !strings.Contains(sent, "POST /v1/chat/completions") {
		t.Fatalf("the model's address: %.200s", sent)
	}
	if !strings.HasPrefix(out, "Run "+rumTestRun+", judge local:fake\n") || !strings.Contains(out, "asked 3: yes 1, no 1, unclear 1, failed 0") ||
		!strings.Contains(out, "fixes links written 1; answers remembered 3") || !strings.Contains(out, "1 related links written") {
		t.Fatalf("printed: %s", out)
	}
}

func TestLocalWithAnAddressOffThisNetworkSendsNothingAnywhere(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, "http://judge.example.com:8080")
	resolveAs(map[string][]string{"judge.example.com": {"93.184.216.34"}})
	judgeDial = func(ctx context.Context, network, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, network, judge.srv.Listener.Addr().String())
	}
	code, out, errOut := rum(context.Background(), "run", "--judge", "local")
	if code != rumJudgeConf || !strings.Contains(errOut, "--judge hosted") || out != "" {
		t.Fatalf("exit %d: %s%s", code, out, errOut)
	}
	if server.order() != "" || judge.conns != 0 || judge.everything() != "" {
		t.Fatalf("something was sent: server %q, judge connections %d", server.order(), judge.conns)
	}
	if code, _, errOut := rum(context.Background(), "report", "--judge", "local"); code != rumJudgeConf || server.order() != "" || judge.conns != 0 {
		t.Fatalf("report: exit %d %s", code, errOut)
	}
	code, _, errOut = rum(context.Background(), "run", "--judge", "hosted")
	if code != rumDone || len(judge.asked()) != 1 || server.named("ruminate_answers")[0].args["judge"] != "hosted:judge.example.com:fake" {
		t.Fatalf("hosted, the same address: exit %d %s", code, errOut)
	}
	if !strings.Contains(judge.everything(), "p1") {
		t.Fatal("the recorder did not see the question, so its silence above proves nothing")
	}
}

func TestAHostDeclaredLocalIsAskedUnderLocal(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, "http://judge.example.com:8080")
	t.Setenv("MCM_RUMINATE_JUDGE_LOCAL_HOSTS", "other.example.com, Judge.Example.com")
	resolveAs(map[string][]string{"judge.example.com": {"93.184.216.34"}})
	judgeDial = func(ctx context.Context, network, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, network, judge.srv.Listener.Addr().String())
	}
	code, _, errOut := rum(context.Background(), "run")
	if code != rumDone || len(judge.asked()) != 1 {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if strings.Count(errOut, "is taken as local because MCM_RUMINATE_JUDGE_LOCAL_HOSTS names it") != 1 {
		t.Fatalf("a run that is local only by the list did not say so once: %s", errOut)
	}
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv("MCM_RUMINATE_JUDGE_LOCAL_HOSTS", "127.0.0.1")
	if _, _, errOut := rum(context.Background(), "run"); strings.Contains(errOut, "LOCAL_HOSTS") {
		t.Fatalf("an address that is local anyway was said to be local by the list: %s", errOut)
	}
}

func TestTheJudgeKeyGoesToTheJudgeAndNowhereElse(t *testing.T) {
	for _, from := range []string{"environment", "file"} {
		t.Run(from, func(t *testing.T) {
			server := newRumFake(t, []rumQuestion{q(1, 1)})
			judge := newRumJudge(t, func(n int, _ string, w http.ResponseWriter, _ *http.Request) string {
				if n == 1 {
					http.Error(w, "busy", http.StatusServiceUnavailable)
					return ""
				}
				return "YES"
			})
			rumSetup(t, server.srv.URL, judge.srv.URL)
			if from == "file" {
				path := filepath.Join(t.TempDir(), "key")
				os.WriteFile(path, []byte("  "+rumTestKey+"  \nsecond line\n"), 0o600)
				makePrivate(path, false)
				t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", path)
			} else {
				t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
				t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", filepath.Join(t.TempDir(), "absent"))
			}
			code, out, errOut := rum(context.Background(), "run", "--json")
			if code != rumDone {
				t.Fatalf("exit %d: %s", code, errOut)
			}
			if !strings.Contains(judge.everything(), "Authorization: Bearer "+rumTestKey+"\r\n") {
				t.Fatal("the judge was not given the key")
			}
			if strings.Contains(server.everything()+out+errOut, rumTestKey) || server.order() == "" {
				t.Fatalf("the key left for somewhere other than the judge: %s%s", out, errOut)
			}
		})
	}
}

func TestAKeyFileThatCannotBeReadStopsTheRunBeforeAnythingIsAsked(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	missing := filepath.Join(t.TempDir(), "absent-key-file")
	t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", missing)
	code, _, errOut := rum(context.Background(), "run")
	if code != rumJudgeConf || !strings.Contains(errOut, "MCM_RUMINATE_JUDGE_KEY_FILE") || server.order() != "" || len(judge.asked()) != 0 {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	empty := filepath.Join(t.TempDir(), "empty")
	os.WriteFile(empty, []byte("\n"+rumTestKey+"\n"), 0o600)
	makePrivate(empty, false)
	t.Setenv("MCM_RUMINATE_JUDGE_KEY_FILE", empty)
	if code, _, errOut := rum(context.Background(), "run"); code != rumJudgeConf || strings.Contains(errOut, rumTestKey) {
		t.Fatalf("a file with no key on its first line: exit %d: %s", code, errOut)
	}
}

func TestAnArgumentTheCommandDoesNotTakeIsRefusedAndNeverEchoed(t *testing.T) {
	server := newRumFake(t)
	rumSetup(t, server.srv.URL, "http://127.0.0.1:1")
	for _, args := range [][]string{
		{"run", "--key", rumTestKey}, {"run", rumTestKey}, {"run", "--judge"}, {"run", "--judge", "local", "--judge", "none"},
		{"run", "--limit", "0"}, {"run", "--limit", "x" + rumTestKey}, {"run", "--judge", rumTestKey}, {"undo"}, {"undo", "--run", ""},
		{"recall", "--pairs", "-1"}, {rumTestKey}, {}, {"links", "--settle", "yes"}, {"report", "--days", "0"},
	} {
		code, out, errOut := rum(context.Background(), args...)
		if code != rumUsage || strings.Contains(out+errOut, rumTestKey) || !strings.Contains(errOut, "usage:") {
			t.Errorf("%v: exit %d: %s%s", args, code, out, errOut)
		}
	}
	if server.order() != "" {
		t.Fatalf("a refused command reached the server: %s", server.order())
	}
}

func TestAJudgeThatKeepsFailingStopsTheRunWithItsOwnCodeAfterStoringWhatWasAnswered(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 1), q(3, 2), q(4, 2), q(5, 3)}, []rumQuestion{q(6, 4)})
	judge := newRumJudge(t, func(n int, _ string, w http.ResponseWriter, _ *http.Request) string {
		if n == 1 {
			return "YES"
		}
		http.Error(w, "down", http.StatusBadGateway)
		return ""
	})
	slept := rumSetup(t, server.srv.URL, judge.srv.URL)
	rumBackoff = time.Second
	code, out, errOut := rum(context.Background(), "run")
	if code != rumJudgeFailed || !strings.Contains(errOut, "failed 3 times in a row") || !strings.Contains(errOut, "the judge answered 502") {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if got := server.order(); got != "questions answers" {
		t.Fatalf("calls: %s", got)
	}
	if got := verdicts(server.named("ruminate_answers")[0]); got != "rule#1>error#1=yes rule#2>error#1=failed rule#3>error#2=failed rule#4>error#2=failed" {
		t.Fatalf("answers: %s", got)
	}
	if len(judge.asked()) != 4 || !reflect.DeepEqual(*slept, []time.Duration{time.Second, 2 * time.Second}) {
		t.Fatalf("asked %d, waited %v", len(judge.asked()), *slept)
	}
	if !strings.Contains(out, "asked 4: yes 1, no 0, unclear 0, failed 3") || strings.Contains(out, "related") {
		t.Fatalf("printed: %s", out)
	}
}

func TestTheFailuresAllowedInARowIsASetting(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 1)})
	judge := newRumJudge(t, func(_ int, _ string, w http.ResponseWriter, _ *http.Request) string {
		http.Error(w, "down", http.StatusBadGateway)
		return ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1")
	if code, _, _ := rum(context.Background(), "run"); code != rumJudgeFailed || len(judge.asked()) != 1 {
		t.Fatalf("exit %d after %d questions", code, len(judge.asked()))
	}
}

func TestAPairThatFailedIsNotAskedTwiceInOneRunAndTheRunEnds(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2)}, []rumQuestion{q(1, 1), q(3, 3)}, []rumQuestion{q(1, 1)}, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, func(_ int, user string, w http.ResponseWriter, _ *http.Request) string {
		if strings.Contains(user, "n1 ") {
			http.Error(w, "no", http.StatusBadRequest)
			return ""
		}
		return "NO"
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "run", "--json")
	if code != rumDone {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if got := server.order(); got != "questions answers questions answers questions marks" {
		t.Fatalf("calls: %s", got)
	}
	var tally rumTally
	if json.Unmarshal([]byte(out), &tally) != nil || tally.Asked != 3 || tally.Failed != 1 || tally.No != 2 || len(judge.asked()) != 3 || tally.RunID != rumTestRun {
		t.Fatalf("tally: %s", out)
	}
}

func TestAJudgeThatDoesNotAnswerInTimeIsAFailureNotAWait(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, func(_ int, _ string, _ http.ResponseWriter, r *http.Request) string {
		select {
		case <-r.Context().Done():
		case <-time.After(20 * time.Second):
		}
		return ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv("MCM_RUMINATE_JUDGE_TIMEOUT", "0.2")
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "1")
	started := time.Now()
	code, _, errOut := rum(context.Background(), "run")
	if code != rumJudgeFailed || !strings.Contains(errOut, "MCM_RUMINATE_JUDGE_TIMEOUT") || time.Since(started) > 10*time.Second {
		t.Fatalf("exit %d after %s: %s", code, time.Since(started), errOut)
	}
	if got := verdicts(server.named("ruminate_answers")[0]); got != "rule#1>error#1=failed" {
		t.Fatalf("answers: %s", got)
	}
}

func TestAJudgeThatRedirectsIsAFailureAndTheSecondHostSeesNothing(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	other := newRumJudge(t, nil)
	for _, status := range []int{301, 302, 303, 307, 308} {
		first := newRumJudge(t, func(_ int, _ string, w http.ResponseWriter, _ *http.Request) string {
			w.Header().Set("Location", other.srv.URL+"/v1/chat/completions")
			w.WriteHeader(status)
			return ""
		})
		rumSetup(t, server.srv.URL, first.srv.URL)
		t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
		j, err := makeJudge("local")
		if err != nil {
			t.Fatal(err)
		}
		if _, err := j.ask(context.Background(), "s", "u"); err == nil || strings.Contains(err.Error(), rumTestKey) {
			t.Fatalf("%d: %v", status, err)
		}
	}
	if other.conns != 0 {
		t.Fatal("the redirect was followed")
	}
}

func TestAReplyOverTheLimitIsAFailure(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		io.WriteString(w, `{"choices":[{"message":{"content":"YES"}}],"pad":"`+strings.Repeat("x", judgeReplyMax)+`"}`)
	}))
	defer srv.Close()
	rumSetup(t, "http://127.0.0.1:1", srv.URL)
	j, _ := makeJudge("local")
	if _, err := j.ask(context.Background(), "s", "u"); err == nil {
		t.Fatal("a reply over the limit was read")
	}
}

func TestStoppedWhileTheModelThinksItStoresWhatWasAnsweredAndSaysSo(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 1), q(3, 2)}, []rumQuestion{q(4, 3)})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	judge := newRumJudge(t, func(n int, _ string, _ http.ResponseWriter, r *http.Request) string {
		if n == 2 {
			cancel()
			<-r.Context().Done()
			return ""
		}
		return "YES"
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(ctx, "run")
	if code != rumInterrupted || !strings.Contains(errOut, "stopped on a signal") {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if got := server.order(); got != "questions answers" {
		t.Fatalf("calls: %s", got)
	}
	if got := verdicts(server.named("ruminate_answers")[0]); got != "rule#1>error#1=yes" {
		t.Fatalf("answers: %s", got)
	}
	if !strings.HasPrefix(out, "Run "+rumTestRun) || !strings.Contains(out, "asked 1: yes 1") {
		t.Fatalf("printed: %s", out)
	}
}

func TestStoppedBeforeAnyAnswerItPostsNothing(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	judge := newRumJudge(t, func(_ int, _ string, _ http.ResponseWriter, r *http.Request) string {
		cancel()
		<-r.Context().Done()
		return ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	if code, _, _ := rum(ctx, "run"); code != rumInterrupted || server.order() != "questions" {
		t.Fatalf("exit %d, calls %s", code, server.order())
	}
	cancel()
	if code, _, _ := rum(ctx, "run"); code != rumInterrupted || server.order() != "questions" {
		t.Fatalf("already stopped: exit %d, calls %s", code, server.order())
	}
}

func TestAPostThatGetsNoReplyIsSentAgainTheSameAndThenGivenUp(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	drop := 1
	server.answer = func(n int, w http.ResponseWriter, args map[string]any) bool {
		if _, post := args["answers"]; !post || n > drop {
			return false
		}
		conn, _, _ := w.(http.Hijacker).Hijack()
		conn.Close()
		return true
	}
	judge := newRumJudge(t, nil)
	slept := rumSetup(t, server.srv.URL, judge.srv.URL)
	rumBackoff = time.Second
	code, _, errOut := rum(context.Background(), "run")
	posts := server.named("ruminate_answers")
	if code != rumDone || len(posts) != 2 || !reflect.DeepEqual(posts[0].args, posts[1].args) || posts[0].args["run_id"] != rumTestRun {
		t.Fatalf("exit %d, %d posts: %s", code, len(posts), errOut)
	}
	if len(judge.asked()) != 1 || !reflect.DeepEqual(*slept, []time.Duration{time.Second}) {
		t.Fatalf("asked %d, waited %v", len(judge.asked()), *slept)
	}

	server2 := newRumFake(t, []rumQuestion{q(1, 1)})
	drop = 99
	server2.answer = server.answer
	slept = rumSetup(t, server2.srv.URL, judge.srv.URL)
	rumBackoff = time.Second
	code, _, errOut = rum(context.Background(), "run")
	if code != rumServer || len(server2.named("ruminate_answers")) != rumAttempts || !strings.Contains(errOut, "3 attempts") ||
		!strings.Contains(errOut, "the next run asks them again") || !reflect.DeepEqual(*slept, []time.Duration{time.Second, 2 * time.Second}) {
		t.Fatalf("exit %d, %d posts, waited %v: %s", code, len(server2.named("ruminate_answers")), *slept, errOut)
	}
}

func TestAServerThatDoesNotAnswerInTimeEndsTheCommandWithTheServerCode(t *testing.T) {
	server := newRumFake(t)
	server.answer = func(_ int, _ http.ResponseWriter, _ map[string]any) bool {
		time.Sleep(600 * time.Millisecond)
		return false
	}
	rumSetup(t, server.srv.URL, "")
	t.Setenv("MCM_SERVER_TIMEOUT_S", "0.1")
	started := time.Now()
	code, _, errOut := rum(context.Background(), "survey")
	if code != rumServer || !strings.Contains(errOut, "MCM_SERVER_TIMEOUT_S") || time.Since(started) > 10*time.Second {
		t.Fatalf("exit %d after %s: %s", code, time.Since(started), errOut)
	}
}

func TestARefusalByTheServerEndsTheRunAndIsNotSentAgain(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	server.answer = func(_ int, w http.ResponseWriter, args map[string]any) bool {
		if _, post := args["answers"]; !post {
			return false
		}
		rumObject(w, map[string]string{"error": "question_changed", "detail": "the question's wording changed; fetch the questions again"})
		return true
	}
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, _, errOut := rum(context.Background(), "run")
	if code != rumServer || !strings.Contains(errOut, "question_changed") || server.order() != "questions answers" {
		t.Fatalf("exit %d, calls %s: %s", code, server.order(), errOut)
	}
}

func TestAnswersTheServerRefusedAreCountedAndNotAskedAgain(t *testing.T) {
	batch := []rumQuestion{q(1, 1), q(2, 2)}
	server := newRumFake(t, batch, batch, batch)
	server.answer = func(_ int, w http.ResponseWriter, args map[string]any) bool {
		if _, post := args["answers"]; !post {
			return false
		}
		rumObject(w, map[string]any{"run_id": rumTestRun, "written": 0, "recorded": 0, "refused": map[string]int{"changed": 1, "not_pending": 1}})
		return true
	}
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "run")
	if code != rumDone || server.order() != "questions answers questions marks" || len(judge.asked()) != 2 {
		t.Fatalf("exit %d, calls %s: %s", code, server.order(), errOut)
	}
	if !strings.Contains(out, "answers the server refused 2 (changed 1, not_pending 1)") {
		t.Fatalf("printed: %s", out)
	}
}

func TestAnOlderServerAndAFailureInACapabilityAreSaidPlainly(t *testing.T) {
	server := newRumFake(t)
	server.answer = func(_ int, w http.ResponseWriter, _ map[string]any) bool {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		io.WriteString(w, `{"error":"unknown_capability"}`)
		return true
	}
	rumSetup(t, server.srv.URL, "")
	if code, _, errOut := rum(context.Background(), "report"); code != rumServer || !strings.Contains(errOut, "older than this client") {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	server.answer = func(_ int, w http.ResponseWriter, _ map[string]any) bool {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusInternalServerError)
		io.WriteString(w, `{"error":"failed","detail":"the store is shut"}`)
		return true
	}
	if code, _, errOut := rum(context.Background(), "links"); code != rumServer || !strings.Contains(errOut, "the store is shut") || len(server.named("ruminate_links")) != 1 {
		t.Fatalf("exit %d: %s", code, errOut)
	}
}

func TestTwoRunsOnOneMachineDoNotOverlap(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	path, err := rumLockPath()
	if err != nil {
		t.Fatal(err)
	}
	release, err := takeRunLock(path)
	if err != nil {
		t.Fatal("the test could not take the lock: ", err)
	}
	code, _, errOut := rum(context.Background(), "run")
	if code != rumBusy || server.order() != "" || len(judge.asked()) != 0 || !strings.Contains(errOut, "another run") {
		t.Fatalf("exit %d, calls %q: %s", code, server.order(), errOut)
	}
	release()
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
		t.Fatalf("after the first ended: exit %d: %s", code, errOut)
	}
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
		t.Fatalf("the lock was not given back: exit %d: %s", code, errOut)
	}
}

func TestLimitCountsProblemsAndTheNoModelPassIsGivenTheSameLimit(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 1), q(3, 2)}, []rumQuestion{q(4, 2), q(5, 3), q(6, 3)}, []rumQuestion{q(7, 4)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, _, errOut := rum(context.Background(), "run", "--limit", "2")
	if code != rumDone || len(judge.asked()) != 4 || server.order() != "questions answers questions answers marks" {
		t.Fatalf("exit %d, asked %d, calls %s: %s", code, len(judge.asked()), server.order(), errOut)
	}
	if marks := server.named("ruminate_marks")[0].args; marks["limit"] != float64(2) {
		t.Fatalf("marks: %v", marks)
	}
}

func TestWithNoJudgeOnlyTheNoModelPassIsCalledAndNoJudgeSettingIsNeeded(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	rumSetup(t, server.srv.URL, "")
	code, out, errOut := rum(context.Background(), "run", "--judge", "none", "--limit", "7")
	marks := server.named("ruminate_marks")
	if code != rumDone || server.order() != "marks" || marks[0].args["judge"] != "none" || marks[0].args["limit"] != float64(7) {
		t.Fatalf("exit %d, calls %s: %s", code, server.order(), errOut)
	}
	if !strings.HasPrefix(out, "Run "+rumTestRun+", judge none\n") || strings.Contains(out, "asked") {
		t.Fatalf("printed: %s", out)
	}
	rumSetup(t, server.srv.URL, "")
	if code, _, errOut := rum(context.Background(), "run"); code != rumJudgeConf || !strings.Contains(errOut, "MCM_RUMINATE_JUDGE_URL") {
		t.Fatalf("local with no address: exit %d: %s", code, errOut)
	}
}

func TestARunCanBeNamedToCarryOn(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	given := "rum-20261220T101010Z-ffffffff"
	code, out, _ := rum(context.Background(), "run", "--run", given)
	if code != rumDone || server.named("ruminate_questions")[0].args["run_id"] != given || server.named("ruminate_marks")[0].args["run_id"] != given ||
		!strings.HasPrefix(out, "Run "+given) {
		t.Fatalf("exit %d: %s", code, out)
	}
}

func TestTheOtherCommandsPrintWhatTheServerWrote(t *testing.T) {
	server := newRumFake(t)
	rumSetup(t, server.srv.URL, "")
	for _, c := range []struct {
		args []string
		name string
		want map[string]any
	}{
		{[]string{"survey", "--project", "p1"}, "ruminate_survey", map[string]any{"project": "p1"}},
		{[]string{"links"}, "ruminate_links", map[string]any{"settle": false}},
		{[]string{"links", "--settle"}, "ruminate_links", map[string]any{"settle": true}},
		{[]string{"recall"}, "ruminate_recall", map[string]any{}},
		{[]string{"recall", "--pairs", "5"}, "ruminate_recall", map[string]any{"pairs": float64(5)}},
		{[]string{"undo", "--run", rumTestRun}, "ruminate_undo", map[string]any{"run_id": rumTestRun}},
	} {
		code, out, errOut := rum(context.Background(), c.args...)
		calls := server.named(c.name)
		if code != rumDone || out != c.name+" says this\n" || !reflect.DeepEqual(calls[len(calls)-1].args, c.want) {
			t.Errorf("%v: exit %d, %q %s, sent %v", c.args, code, out, errOut, calls[len(calls)-1].args)
		}
	}
	code, out, _ := rum(context.Background(), "survey", "--json")
	if code != rumDone || strings.TrimSpace(out) != `{"text":"ruminate_survey says this"}` {
		t.Fatalf("json: %s", out)
	}
}

func TestAReportAsksTheModelTheServersQuestionsAndSendsEveryAnswerBack(t *testing.T) {
	server := newRumFake(t)
	server.answer = func(n int, w http.ResponseWriter, args map[string]any) bool {
		questions := []map[string]string{}
		given, _ := args["answers"].([]any)
		for i := len(given); i < 3 && len(questions) < 2 && args["final"] != true; i++ {
			questions = append(questions, map[string]string{"a": fmt.Sprintf("rule#%d", i), "b": fmt.Sprintf("rule#%d", i+10),
				"user": fmt.Sprintf(`{"A": "a%d", "B": "b"}`, i), "a_rev": "ra", "b_rev": "rb"})
		}
		rumObject(w, map[string]any{"question_rev": "same1", "system": "SAME TEXT", "questions": questions, "text": fmt.Sprintf("report after %d answers", len(given))})
		return true
	}
	judge := newRumJudge(t, func(n int, _ string, _ http.ResponseWriter, _ *http.Request) string {
		return []string{"YES", "NO", "hmm"}[n-1]
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "report", "--judge", "local", "--limit", "9", "--days", "30", "--as-of", "2026-12-01", "--project", "p1")
	calls := server.named("ruminate_report")
	if code != rumDone || len(calls) != 3 || out != "report after 3 answers\n" {
		t.Fatalf("exit %d, %d calls, %q: %s", code, len(calls), out, errOut)
	}
	last := calls[2].args
	if last["judge"] != "local:fake" || last["limit"] != float64(9) || last["days"] != float64(30) || last["as_of"] != "2026-12-01" ||
		last["project"] != "p1" || last["question_rev"] != "same1" || last["final"] != false || calls[0].args["question_rev"] != "" {
		t.Fatalf("the last call: %v", last)
	}
	said := []string{}
	for _, row := range last["answers"].([]any) {
		m := row.(map[string]any)
		said = append(said, fmt.Sprintf("%v=%v/%v%v:%v", m["a"], m["b"], m["a_rev"], m["b_rev"], m["verdict"]))
	}
	if got := strings.Join(said, " "); got != "rule#0=rule#10/rarb:yes rule#1=rule#11/rarb:no rule#2=rule#12/rarb:unclear" {
		t.Fatalf("answers: %s", got)
	}
	if want := []string{`{"A": "a0", "B": "b"}`, `{"A": "a1", "B": "b"}`, `{"A": "a2", "B": "b"}`}; !reflect.DeepEqual(judge.asked(), want) {
		t.Fatalf("the model was sent %q", judge.asked())
	}
	if !strings.Contains(judge.everything(), "SAME TEXT") {
		t.Fatal("the model was not sent the report's own question")
	}
}

func TestAReportWhoseJudgeKeepsFailingIsPrintedWithWhatWasReadAndExitsWithTheJudgeCode(t *testing.T) {
	server := newRumFake(t)
	server.answer = func(n int, w http.ResponseWriter, args map[string]any) bool {
		questions := []map[string]string{}
		for i := 0; i < 5 && args["final"] != true; i++ {
			questions = append(questions, map[string]string{"a": fmt.Sprintf("rule#%d", i), "b": "rule#9", "user": "{}", "a_rev": "ra", "b_rev": "rb"})
		}
		rumObject(w, map[string]any{"question_rev": "same1", "system": "S", "questions": questions, "text": "what was read"})
		return true
	}
	judge := newRumJudge(t, func(_ int, _ string, w http.ResponseWriter, _ *http.Request) string {
		http.Error(w, "down", http.StatusBadGateway)
		return ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "report", "--judge", "local")
	calls := server.named("ruminate_report")
	if code != rumJudgeFailed || len(calls) != 2 || calls[1].args["final"] != true || len(calls[1].args["answers"].([]any)) != 3 || out != "what was read\n" {
		t.Fatalf("exit %d, %d calls, %q: %s", code, len(calls), out, errOut)
	}
	if code, _, _ := rum(context.Background(), "report"); code != rumDone || len(judge.asked()) != 3 {
		t.Fatalf("with no judge the report asks no model: exit %d", code)
	}
}
