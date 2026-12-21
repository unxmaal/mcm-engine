package main

import (
	"context"
	"encoding/json"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

// #440: a server out of time for a call says it is still working, and the client sends the same call again.

func TestACallTheServerIsStillWorkingOnIsSentAgainTheSameUntilItIsDone(t *testing.T) {
	server := newRumFake(t, []rumQuestion{q(1, 1)})
	server.working = map[string]int{"ruminate_questions": 2, "ruminate_answers": 2, "ruminate_marks": 2}
	judge := newRumJudge(t, nil)
	rumSetup(t, server.srv.URL, judge.srv.URL)
	code, out, errOut := rum(context.Background(), "run", "--json")
	if code != rumDone {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	var doc map[string]any
	if json.Unmarshal([]byte(out), &doc) != nil || doc["asked"] != float64(1) || doc["run_id"] != rumTestRun || doc["related"] != float64(1) {
		t.Fatalf("the run's count: %s", out)
	}
	if len(judge.asked()) != 1 {
		t.Fatalf("the model was asked %d times", len(judge.asked()))
	}
	if got := server.order(); got != "questions questions questions answers answers answers questions marks marks marks" &&
		got != "questions questions questions answers answers answers marks marks marks" {
		t.Fatalf("calls: %s", got)
	}
	asked := server.named("ruminate_questions")
	if asked[0].args["run_id"] != "" || asked[1].args["run_id"] != rumTestRun || asked[2].args["run_id"] != rumTestRun {
		t.Fatalf("the run was not named once: %v %v %v", asked[0].args, asked[1].args, asked[2].args)
	}
	for _, name := range []string{"ruminate_answers", "ruminate_marks"} {
		calls := server.named(name)
		if !reflect.DeepEqual(calls[0].args, calls[1].args) || !reflect.DeepEqual(calls[1].args, calls[2].args) {
			t.Fatalf("%s was not sent again the same: %v, %v", name, calls[0].args, calls[2].args)
		}
	}
	if n := strings.Count(errOut, "still working"); n != 3 {
		t.Fatalf("it says so once a call, not %d times: %s", n, errOut)
	}
}

func TestAReportTheServerIsStillWorkingOnIsPrintedOnceWhenItIsDone(t *testing.T) {
	for _, flags := range [][]string{{"report"}, {"report", "--json"}} {
		server := newRumFake(t)
		server.working = map[string]int{"ruminate_report": 3}
		rumSetup(t, server.srv.URL, "")
		code, out, errOut := rum(context.Background(), flags...)
		if code != rumDone || len(server.named("ruminate_report")) != 4 {
			t.Fatalf("%v: exit %d after %d calls: %s", flags, code, len(server.named("ruminate_report")), errOut)
		}
		if strings.Contains(out, "working") || !strings.Contains(out, "the report") || strings.Count(errOut, "still working") != 1 {
			t.Fatalf("%v printed %q and said %q", flags, out, errOut)
		}
	}
}

func TestAServerThatIsStillWorkingForEverEndsTheCommandWithTheServerCode(t *testing.T) {
	old := rumPieces
	rumPieces = 5
	t.Cleanup(func() { rumPieces = old })
	server := newRumFake(t)
	server.working = map[string]int{"ruminate_report": 1000}
	rumSetup(t, server.srv.URL, "")
	code, out, errOut := rum(context.Background(), "report")
	if code != rumServer || out != "" || len(server.named("ruminate_report")) != 5 || !strings.Contains(errOut, "5 calls") {
		t.Fatalf("exit %d after %d calls: %q %s", code, len(server.named("ruminate_report")), out, errOut)
	}
}

func TestStoppedWhileTheServerIsStillWorkingItStops(t *testing.T) {
	server := newRumFake(t)
	server.working = map[string]int{"ruminate_report": 1000}
	rumSetup(t, server.srv.URL, "")
	ctx, cancel := context.WithCancel(context.Background())
	server.answer = func(n int, _ http.ResponseWriter, _ map[string]any) bool {
		if n == 3 {
			cancel()
		}
		return false
	}
	code, out, _ := rum(ctx, "report")
	if code != rumInterrupted || out != "" || len(server.named("ruminate_report")) > 4 {
		t.Fatalf("exit %d after %d calls: %q", code, len(server.named("ruminate_report")), out)
	}
}
