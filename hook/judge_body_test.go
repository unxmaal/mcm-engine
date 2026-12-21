package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

// #491: extra request fields for the judge, the model that answered, and a structured answer.

const (
	bodySetting   = "MCM_RUMINATE_JUDGE_BODY"
	headerSetting = "MCM_RUMINATE_JUDGE_MODEL_HEADER"
	planted       = "planted-body-491-do-not-echo"
)

type bodyTable struct {
	Extras []struct {
		Text   string         `json:"text"`
		Why    string         `json:"why"`
		Fields map[string]any `json:"fields"`
	} `json:"extras"`
	Models []struct {
		Body    string      `json:"body"`
		Headers [][2]string `json:"headers"`
		Header  string      `json:"header"`
		Model   string      `json:"model"`
	} `json:"models"`
	HeaderNames []struct {
		Text string `json:"text"`
		Ok   bool   `json:"ok"`
		Name string `json:"name"`
	} `json:"header_names"`
}

func loadBodyTable(t *testing.T) bodyTable {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "judge.json"))
	if err != nil {
		t.Fatal(err)
	}
	var table bodyTable
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&table); err != nil {
		t.Fatal(err)
	}
	if len(table.Extras) < 30 || len(table.Models) < 20 || len(table.HeaderNames) < 10 {
		t.Fatal("the table the Python judge is held to has lost its #491 rows")
	}
	return table
}

func canonical(t *testing.T, v any) string {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestTheBodySettingAndTheModelHeaderAreReadByTheTableThePythonJudgeIsHeldTo(t *testing.T) {
	table := loadBodyTable(t)
	for _, row := range table.Extras {
		fields, why := judgeExtra(row.Text)
		if why != row.Why {
			t.Errorf("body %.40q: %q, the table says %q", row.Text, why, row.Why)
			continue
		}
		if why == "" && canonical(t, fields) != canonical(t, orEmpty(row.Fields)) {
			t.Errorf("body %.40q: %s, the table says %s", row.Text, canonical(t, fields), canonical(t, orEmpty(row.Fields)))
		}
	}
	for _, row := range table.HeaderNames {
		name, ok := judgeHeaderName(row.Text)
		if ok != row.Ok || (ok && name != row.Name) {
			t.Errorf("header name %q: %q %v, the table says %q %v", row.Text, name, ok, row.Name, row.Ok)
		}
	}
}

func orEmpty(m map[string]any) map[string]any {
	if m == nil {
		return map[string]any{}
	}
	return m
}

func TestTheModelThatAnsweredReadsByTheTable(t *testing.T) {
	table := loadBodyTable(t)
	var row int
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		for _, h := range table.Models[row].Headers {
			w.Header().Add(h[0], h[1])
		}
		io.WriteString(w, table.Models[row].Body)
	}))
	defer srv.Close()
	for i, m := range table.Models {
		row = i
		rumSetup(t, "http://127.0.0.1:1", srv.URL)
		t.Setenv(headerSetting, m.Header)
		j, err := makeJudge("local")
		if err != nil {
			t.Fatal(err)
		}
		got, err := j.exchange(context.Background(), "s", "u")
		if err != nil || judgeVerdict(got.Text) != "yes" || got.Model != m.Model {
			t.Errorf("row %d (%q, %v): %q %v %v, the table says %q", i, m.Header, m.Headers, got.Model, got.Text, err, m.Model)
		}
	}
}

// bodyJudge is a chat endpoint that keeps each request body and makes its reply from it.
type bodyJudge struct {
	mu     sync.Mutex
	bodies []map[string]any
	raws   []string
	srv    *httptest.Server
}

func newBodyJudge(t *testing.T, reply func(n int, body map[string]any, w http.ResponseWriter) (content, model string)) *bodyJudge {
	t.Helper()
	j := &bodyJudge{}
	j.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		json.Unmarshal(raw, &body)
		j.mu.Lock()
		j.bodies = append(j.bodies, body)
		j.raws = append(j.raws, string(raw))
		n := len(j.bodies)
		j.mu.Unlock()
		content, model := reply(n, body, w)
		doc := map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": content}}}}
		if model != "" {
			doc["model"] = model
		}
		json.NewEncoder(w).Encode(doc)
	}))
	t.Cleanup(j.srv.Close)
	return j
}

func (j *bodyJudge) seen() int {
	j.mu.Lock()
	defer j.mu.Unlock()
	return len(j.bodies)
}

func verdictRows(c rumSeen) []map[string]any {
	var out []map[string]any
	rows, _ := c.args["answers"].([]any)
	for _, row := range rows {
		out = append(out, row.(map[string]any))
	}
	return out
}

func allVerdicts(server *rumFake) string {
	var parts []string
	for _, c := range server.named("ruminate_answers") {
		for _, row := range verdictRows(c) {
			parts = append(parts, row["verdict"].(string))
		}
	}
	return strings.Join(parts, " ")
}

func TestAJudgeThatAnswersEmptyUnlessTheRequestCarriesAFieldFailsWithoutTheSettingAndAnswersWithIt(t *testing.T) {
	needs := func(n int, body map[string]any, w http.ResponseWriter) (string, string) {
		if reflect.DeepEqual(body["chat_template_kwargs"], map[string]any{"enable_thinking": false}) {
			return "YES", ""
		}
		return "", ""
	}
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2), q(3, 3), q(4, 4)})
	judge := newBodyJudge(t, needs)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "run")
	if code != rumJudgeFailed || !strings.Contains(out+errOut, "failed 3 times in a row") {
		t.Fatalf("without the setting: exit %d: %s%s", code, out, errOut)
	}
	if got := allVerdicts(server); got != "failed failed failed" {
		t.Fatalf("an empty reply was posted as %q, and only failed may be", got)
	}

	server = newRumFake(t, []rumQuestion{q(1, 1), q(2, 2)})
	judge = newBodyJudge(t, needs)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv(bodySetting, `{"chat_template_kwargs": {"enable_thinking": false}}`)
	code, out, errOut = rum(context.Background(), "run")
	if code != rumDone || allVerdicts(server) != "yes yes" {
		t.Fatalf("with the setting: exit %d, %q: %s%s", code, allVerdicts(server), out, errOut)
	}
	sent := judge.bodies[0]
	if !reflect.DeepEqual(sent["chat_template_kwargs"], map[string]any{"enable_thinking": false}) || sent["model"] != "fake" ||
		sent["temperature"] != float64(0) || sent["max_tokens"] != float64(16) || len(sent["messages"].([]any)) != 2 || len(sent) != 5 {
		t.Fatalf("the request: %s", judge.raws[0])
	}
}

func TestABodyMayReplaceTheNumbersAndNothingElseOfTheRequest(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) { return "NO", "" })
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv(bodySetting, `{"max_tokens": 64, "seed": 3, "response_format": {"type": "json_object"}}`)
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
		t.Fatal(errOut)
	}
	sent := judge.bodies[0]
	if sent["max_tokens"] != float64(64) || sent["seed"] != float64(3) || sent["model"] != "fake" || sent["temperature"] != float64(0) ||
		!reflect.DeepEqual(sent["response_format"], map[string]any{"type": "json_object"}) {
		t.Fatalf("the request: %s", judge.raws[0])
	}
}

func TestABodyThatSetsModelOrMessagesSendsNothingAndExitsWithTheSettingsCode(t *testing.T) {
	for _, text := range []string{`{"model": "` + planted + `"}`, `{"messages": ["` + planted + `"]}`, `{"stream": "` + planted + `"}`,
		`{"MODEL": "` + planted + `"}`, `["` + planted + `"]`, `{"` + planted + `"`, `{"a": "` + planted + strings.Repeat("x", 5000) + `"}`} {
		for _, command := range [][]string{{"run"}, {"run", "--judge", "hosted"}, {"report", "--judge", "local"}, {"schedule", "--install"}} {
			server := newRumFake(t, []rumQuestion{q(1, 1)})
			judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) { return "YES", "" })
			rumSetup(t, server.srv.URL, judge.srv.URL)
			t.Setenv(bodySetting, text)
			code, out, errOut := rum(context.Background(), command...)
			if code != rumJudgeConf || !strings.Contains(errOut, bodySetting) || strings.Contains(out+errOut, planted) {
				t.Fatalf("%v with %.40q: exit %d: %s%s", command, text, code, out, errOut)
			}
			if judge.seen() != 0 || server.order() != "" {
				t.Fatalf("%v with %.40q: a request was sent (judge %d, server %q)", command, text, judge.seen(), server.order())
			}
		}
	}
}

func TestAModelHeaderThatIsNotAHeaderNameSendsNothingAndNamesTheSetting(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) { return "YES", "" })
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv(headerSetting, "X Model: "+planted)
	code, out, errOut := rum(context.Background(), "run")
	if code != rumJudgeConf || !strings.Contains(errOut, headerSetting) || strings.Contains(out+errOut, planted) || judge.seen() != 0 || server.order() != "" {
		t.Fatalf("exit %d: %s%s", code, out, errOut)
	}
}

func TestTheBodyDoesNotChangeWhereTheKeyMayGo(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) { return "YES", "" })
	rumSetup(t, server.srv.URL, "http://192.168.77.20:4000")
	t.Setenv("MCM_RUMINATE_JUDGE_KEY", rumTestKey)
	t.Setenv(bodySetting, `{"seed": 1, "note": "`+planted+`"}`)
	code, out, errOut := rum(context.Background(), "run")
	if code != rumJudgeConf || !strings.Contains(errOut, "MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1") || strings.Contains(out+errOut, rumTestKey) ||
		strings.Contains(out+errOut, planted) || judge.seen() != 0 || server.order() != "" {
		t.Fatalf("exit %d: %s%s", code, out, errOut)
	}
}

func TestTheExtraBodyAppearsInNoOutputAndIsNeverSentToTheServer(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2)})
	judge := newBodyJudge(t, func(n int, _ map[string]any, _ http.ResponseWriter) (string, string) {
		return []string{"YES", "perhaps"}[n-1], "m-a"
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv(bodySetting, `{"seed": 1, "note": "`+planted+`"}`)
	for _, command := range [][]string{{"run"}, {"run", "--json"}, {"report", "--judge", "local"}, {"schedule", "--print"}} {
		code, out, errOut := rum(context.Background(), command...)
		if strings.Contains(out+errOut, planted) {
			t.Fatalf("%v printed the body (exit %d): %s%s", command, code, out, errOut)
		}
	}
	if strings.Contains(server.everything(), planted) {
		t.Fatal("the body went to the server")
	}
	if judge.seen() == 0 || !strings.Contains(judge.raws[0], planted) {
		t.Fatal("the body did not reach the judge")
	}
}

func TestAReplyThatIsAStructuredAnswerIsTheAnswer(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2), q(3, 3), q(4, 4)})
	judge := newBodyJudge(t, func(n int, _ map[string]any, _ http.ResponseWriter) (string, string) {
		return []string{`{"answer": "yes"}`, `{"verdict": "NO"}`, `{"answer": true}`, `{"answer": "maybe"}`}[n-1], ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
		t.Fatal(errOut)
	}
	if got := allVerdicts(server); got != "yes no yes unclear" {
		t.Fatalf("answers: %s", got)
	}
}

func TestAnEmptyReplyIsFailedNeverNoAndItsRunLengthStopsTheRun(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2), q(3, 3), q(4, 4), q(5, 5)})
	judge := newBodyJudge(t, func(n int, _ map[string]any, _ http.ResponseWriter) (string, string) {
		return []string{"", "<think>x</think>", "NO", "", " \n"}[n-1], ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv("MCM_RUMINATE_MAX_FAILURES", "9")
	code, out, errOut := rum(context.Background(), "run", "--json")
	if code != rumDone {
		t.Fatalf("exit %d: %s%s", code, out, errOut)
	}
	if got := allVerdicts(server); got != "failed failed no failed failed" {
		t.Fatalf("answers: %s", got)
	}
	var tally rumTally
	if json.Unmarshal([]byte(out), &tally) != nil || tally.No != 1 || tally.Failed != 4 || tally.Unclear != 0 {
		t.Fatalf("tally: %s", out)
	}
}

func TestTheModelThatAnsweredIsSentWithEachAnswerAndAbsentStaysAbsent(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1), q(2, 2), q(3, 3)})
	judge := newBodyJudge(t, func(n int, _ map[string]any, w http.ResponseWriter) (string, string) {
		switch n {
		case 1:
			return "YES", "alias-a"
		case 2:
			w.Header().Set("X-Served-By", "header-b")
			return "NO", "alias-a"
		}
		return "NO", ""
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	t.Setenv(headerSetting, "x-served-by")
	code, out, errOut := rum(context.Background(), "run", "--batch", "10")
	if code != rumDone {
		t.Fatalf("exit %d: %s%s", code, out, errOut)
	}
	rows := verdictRows(server.named("ruminate_answers")[0])
	if len(rows) != 3 || rows[0]["answered_by"] != "alias-a" || rows[1]["answered_by"] != "header-b" {
		t.Fatalf("answers: %v", rows)
	}
	if _, has := rows[2]["answered_by"]; has {
		t.Fatalf("a model nobody named was guessed: %v", rows[2])
	}
	if !strings.Contains(out, "answered by") || !strings.Contains(out, "alias-a") || !strings.Contains(out, "header-b") {
		t.Fatalf("printed: %s", out)
	}
}

func TestTheModelNameIsCutAndCleanedBeforeItIsSent(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) {
		return "NO", "m\x1b[31m\x00\n" + strings.Repeat("y", 400) + "\u202e"
	})
	rumSetup(t, server.srv.URL, judge.srv.URL)
	if code, _, errOut := rum(context.Background(), "run"); code != rumDone {
		t.Fatal(errOut)
	}
	name, _ := verdictRows(server.named("ruminate_answers")[0])[0]["answered_by"].(string)
	if !strings.HasPrefix(name, "m[31m") || len(name) > 128 || strings.ContainsFunc(name, func(r rune) bool { return r < ' ' || r > '~' }) {
		t.Fatalf("sent %q", name)
	}
}

// unattendedWith installs a schedule, then runs unattended with the judge naming the given model each time.
func TestAChangedAnsweringModelIsReportedOnceAndAbsentOrSameIsNot(t *testing.T) {
	models := []string{"", "m-a", "m-a", "m-b", "", "m-b", "", "m-b", "m-c"}
	var which int
	server := newRumFake(t)
	judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) { return "NO", models[which] })
	rumSetup(t, server.srv.URL, judge.srv.URL)
	dir := schedDir()
	schedKeyFile(t)
	if code, _, errOut := rum(context.Background(), "schedule", "--install"); code != rumDone {
		t.Fatal(errOut)
	}
	for _, name := range []string{"URL", "MODEL", "KEY_FILE"} {
		t.Setenv("MCM_RUMINATE_JUDGE_"+name, "")
	}
	at := schedClock(t, time.Date(2026, 12, 21, 5, 0, 0, 0, time.UTC))
	said := []string{}
	status := func() string {
		var page bytes.Buffer
		statusTo(&page, nil)
		return page.String()
	}
	for which = range models {
		server.mu.Lock()
		server.batches = [][]rumQuestion{{q(1, 1)}}
		server.mu.Unlock()
		code, out, errOut := rum(context.Background(), "run", "--unattended")
		if code != rumDone || out != "" {
			t.Fatalf("run %d: exit %d: %q %q", which, code, out, errOut)
		}
		if errOut != "" {
			said = append(said, errOut)
		}
		state := schedState(t, dir)
		switch which {
		case 0:
			if state.AnsweredBy != "" || state.AnsweredByWas != "" {
				t.Fatalf("run 0 had no model and the state names one: %+v", state)
			}
		case 1, 2:
			if state.AnsweredBy != "m-a" || state.AnsweredByWas != "" || strings.Contains(status(), "changed") {
				t.Fatalf("run %d: first sight of a model, or the same one, is not a change: %+v\n%s", which, state, status())
			}
		case 3:
			if state.AnsweredBy != "m-b" || state.AnsweredByWas != "m-a" || !strings.Contains(status(), "answering model changed from m-a to m-b") {
				t.Fatalf("run 3: %+v\n%s", state, status())
			}
		case 4:
			if state.AnsweredBy != "m-b" || state.AnsweredByWas != "m-a" || !strings.Contains(status(), "from m-a to m-b") {
				t.Fatalf("run 4: a run that names no model neither clears a change nor makes one: %+v\n%s", state, status())
			}
		case 5:
			if state.AnsweredBy != "m-b" || state.AnsweredByWas != "" || strings.Contains(status(), "changed") {
				t.Fatalf("run 5: the same model after a change: %+v\n%s", state, status())
			}
		case 6, 7:
			if state.AnsweredBy != "m-b" || state.AnsweredByWas != "" || strings.Contains(status(), "changed") {
				t.Fatalf("run %d: %+v\n%s", which, state, status())
			}
		case 8:
			if state.AnsweredBy != "m-c" || state.AnsweredByWas != "m-b" || !strings.Contains(status(), "from m-b to m-c") {
				t.Fatalf("run 8: %+v\n%s", state, status())
			}
		}
		*at = at.Add(6 * time.Hour)
	}
	if len(said) != 2 || !strings.Contains(said[0], "m-a") || !strings.Contains(said[0], "m-b") || !strings.Contains(said[1], "m-c") {
		t.Fatalf("a change is said once each time it happens: %q", said)
	}
}

func TestAScheduledRunReadsTheBodyAndTheHeaderItKeptAndPrintHidesTheBody(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	judge := newBodyJudge(t, func(int, map[string]any, http.ResponseWriter) (string, string) { return "YES", "" })
	rumSetup(t, server.srv.URL, judge.srv.URL)
	dir := schedDir()
	schedKeyFile(t)
	t.Setenv(bodySetting, `{"seed": 41, "note": "`+planted+`"}`)
	t.Setenv(headerSetting, "X-Served-By")
	code, out, errOut := rum(context.Background(), "schedule", "--print")
	if code != rumDone || strings.Contains(out+errOut, planted) || !strings.Contains(out, "RUMINATE_JUDGE_BODY") || !strings.Contains(out, "X-Served-By") {
		t.Fatalf("print: exit %d: %s%s", code, out, errOut)
	}
	if code, _, errOut := rum(context.Background(), "schedule", "--install"); code != rumDone {
		t.Fatal(errOut)
	}
	if kept, _ := os.ReadFile(filepath.Join(dir, "ruminate-schedule.json")); !strings.Contains(string(kept), "RUMINATE_JUDGE_BODY") {
		t.Fatalf("the schedule does not keep the body: %s", kept)
	}
	for _, name := range []string{"URL", "MODEL", "KEY_FILE", "BODY", "MODEL_HEADER"} {
		t.Setenv("MCM_RUMINATE_JUDGE_"+name, "")
	}
	if code, out, errOut := rum(context.Background(), "run", "--unattended"); code != rumDone || out != "" || errOut != "" {
		t.Fatalf("exit %d: %q %q", code, out, errOut)
	}
	if judge.seen() != 1 || judge.bodies[0]["seed"] != float64(41) {
		t.Fatalf("the scheduled run did not send the body it kept: %v", judge.raws)
	}
	if raw, _ := os.ReadFile(filepath.Join(dir, "ruminate-state.json")); strings.Contains(string(raw), planted) {
		t.Fatalf("the state line holds the body: %s", raw)
	}
}
