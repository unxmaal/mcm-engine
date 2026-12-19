package main

import (
	"os"
	"strings"
	"testing"
)

const (
	banLists    = "[KNOWLEDGE/DECISION #1716] ban lists live outside the project: every scan takes a list path\n  Tags: denylist\n  Match: ban lists are kept"
	carListing  = "[KNOWLEDGE/FINDING #143] dealer doc fees: listings expose a fees list\n  Tags: fees\n  Match: helix listings expose"
	unhashable  = "[ERROR #88] TypeError: unhashable type: 'list' when a Counter is fed rows whose key is a list\n  Fix: make the key a tuple\n  Match: unhashable type list"
	unhashRule  = "[RULE #901] A dict or Counter key built from a JSON row must be hashable: unhashable type list means convert to a tuple (python)\n  Match: unhashable list"
	unhashThird = "[NEGATIVE #12] python: assumed a list could key a set; TypeError unhashable type\n  Fix: use frozenset or tuple\n  Match: unhashable type"
)

func failedBash(root, text string) []byte {
	return event(map[string]any{"session_id": "s1", "cwd": root, "tool_name": "Bash", "error": text})
}

const listError = "Exit code 1\nTraceback (most recent call last):\n  File \"<stdin>\", line 5, in <module>\nTypeError: unhashable type: 'list'"

func TestAFailureLookupThatMatchesOnOneWordSaysNothing(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	fakeKB(t, func(string) string { return banLists + "\n\n" + carListing })
	if out := captured(t, func() { runPostToolUseFailure(failedBash(root, listError)) }); out != "" {
		t.Errorf("entries that share one word with the error were shown: %q", out)
	}
	log, _ := os.ReadFile(eventsPath(root))
	if !strings.Contains(string(log), `"status":"weak"`) || !strings.Contains(string(log), `"turned_away":2`) {
		t.Errorf("events:\n%s", log)
	}
}

func TestAFailureLookupShowsOnlyTheEntriesThatShareTwoWordsWithTheError(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	fakeKB(t, func(string) string { return banLists + "\n\n" + unhashable + "\n\n" + carListing })
	out := captured(t, func() { runPostToolUseFailure(failedBash(root, listError)) })
	if !strings.Contains(out, "ERROR #88") || !strings.Contains(out, "make the key a tuple") {
		t.Fatalf("the matching error was not shown: %q", out)
	}
	if strings.Contains(out, "#1716") || strings.Contains(out, "#143") {
		t.Errorf("a one-word match rode along: %q", out)
	}
}

func TestAFailureLookupShowsAtMostTwoEntriesAndStaysSmall(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	long := unhashRule + "\n  " + strings.Repeat("more words about hashing ", 80)
	fakeKB(t, func(string) string { return long + "\n\n" + unhashable + "\n\n" + unhashThird })
	out := captured(t, func() { runPostToolUseFailure(failedBash(root, listError)) })
	n := strings.Count(out, "RULE #901") + strings.Count(out, "ERROR #88") + strings.Count(out, "NEGATIVE #12")
	if n != failureShowMax || len(out) > 1400 {
		t.Errorf("%d entries, %d bytes: %q", n, len(out), out)
	}
}

func TestThePlainHooksFailureLookupIsUnchanged(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "")
	fakeKB(t, func(string) string { return banLists + "\n\n" + carListing })
	if out := captured(t, func() { runPostToolUseFailure(failedBash(root, listError)) }); !strings.Contains(out, "#1716") || !strings.Contains(out, "#143") {
		t.Errorf("the plain hook's recorded behaviour changed: %q", out)
	}
}

func TestAnEntryThatSharesWordsOnlyInItsBodyIsTurnedAway(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	body := "[KNOWLEDGE/FINDING #108] svg lane: three methods measured\n  the model raised TypeError once; unhashable type\n  Match: typeerror unhashable"
	fakeKB(t, func(string) string { return body })
	if out := captured(t, func() { runPostToolUseFailure(failedBash(root, listError)) }); out != "" {
		t.Errorf("an entry whose title says nothing of the error was shown: %q", out)
	}
}
