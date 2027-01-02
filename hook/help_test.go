package main

import (
	"os"
	"strings"
	"testing"
	"time"
)

func TestHelpListsEveryCommandAPersonCanRun(t *testing.T) {
	for _, ask := range []string{"--help", "-h", "help"} {
		var code int
		said := captured(t, func() { code = run([]string{ask}) })
		if code != 0 {
			t.Errorf("%s exits %d", ask, code)
		}
		for _, name := range []string{"pair", "status", "unpair", "ruminate", "admin", "mcp", "version"} {
			if !strings.Contains(said, "\n  "+name+" ") {
				t.Errorf("%s does not list %q:\n%s", ask, name, said)
			}
		}
		for name := range commands {
			if hidden := strings.HasPrefix(name, "x-"); hidden == strings.Contains(said, name) {
				t.Errorf("%s: event %q, hidden %v, is listed or missing against that", ask, name, hidden)
			}
		}
	}
}

func TestNoArgumentIsSilentUnlessAPersonIsAtTheTerminal(t *testing.T) {
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	w.Close()
	old := os.Stdin
	os.Stdin = r
	defer func() { os.Stdin = old }()
	mode := preparedArg
	defer func() { preparedArg = mode }()
	for _, args := range [][]string{{}, {"no-such-event"}, {"prepared", "no-such-event"}} {
		if said := captured(t, func() { run(args) }); said != "" {
			t.Errorf("%v from a host said %q", args, said)
		}
	}
	was := personHere
	personHere = func() bool { return true }
	defer func() { personHere = was }()
	if said := captured(t, func() { run(nil) }); !strings.Contains(said, "pair") {
		t.Errorf("no argument at a terminal said %q", said)
	}
	if said := captured(t, func() { run([]string{"no-such-event"}) }); said != "" {
		t.Errorf("an unknown event at a terminal said %q", said)
	}
}

func TestVersionDoesNotWaitForInput(t *testing.T) {
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	defer w.Close()
	old := os.Stdin
	os.Stdin = r
	defer func() { os.Stdin = old }()
	said := make(chan string, 1)
	go func() { said <- captured(t, func() { run([]string{"version"}) }) }()
	select {
	case got := <-said:
		if got != "mcm-hook "+version+"\n" {
			t.Errorf("%q", got)
		}
	case <-time.After(20 * time.Second):
		w.Close()
		<-said
		t.Error("it waited for input that never came")
	}
}
