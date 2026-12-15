package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"
)

var workNow = time.Date(2026, 12, 15, 21, 30, 0, 0, time.UTC)

func beadsFixture(t *testing.T, tool, name string) []byte {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "beads", tool, name))
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

// toolIDs are the ids a tool's own command printed, as a list or under "issues".
func toolIDs(t *testing.T, tool, name string) []string {
	t.Helper()
	raw := beadsFixture(t, tool, name)
	var rows []struct {
		ID string `json:"id"`
	}
	if json.Unmarshal(raw, &rows) != nil {
		var wrapped struct {
			Issues []struct {
				ID string `json:"id"`
			} `json:"issues"`
		}
		if err := json.Unmarshal(raw, &wrapped); err != nil {
			t.Fatal(err)
		}
		rows = wrapped.Issues
	}
	ids := []string{}
	for _, r := range rows {
		if r.ID == "" {
			t.Fatalf("%s/%s has a row with no id", tool, name)
		}
		ids = append(ids, r.ID)
	}
	sort.Strings(ids)
	return ids
}

func itemIDs(items []workItem) []string {
	ids := []string{}
	for _, it := range items {
		ids = append(ids, it.ID)
	}
	sort.Strings(ids)
	return ids
}

func workLine(fields string) string { return "{" + fields + "}\n" }

func open(id string, more ...string) string {
	return workLine(strings.Join(append([]string{`"id":"` + id + `","title":"T ` + id + `","status":"open","priority":2`}, more...), ","))
}

func depOn(pairs ...string) string {
	var edges []string
	for i := 0; i+1 < len(pairs); i += 2 {
		edges = append(edges, `{"depends_on_id":"`+pairs[i]+`","type":"`+pairs[i+1]+`"}`)
	}
	return `"dependencies":[` + strings.Join(edges, ",") + `]`
}

func TestTheReaderListsWhatEachToolsOwnCommandsList(t *testing.T) {
	for _, tool := range []string{"bd", "br", "br-edge"} {
		got := readWork(beadsFixture(t, tool, "issues.jsonl"), workNow)
		wantClaimed, wantReady := toolIDs(t, tool, "cmd-list-in_progress.json"), toolIDs(t, tool, "cmd-ready.json")
		if len(wantClaimed) == 0 || len(wantReady) == 0 {
			t.Fatalf("%s: the fixture proves nothing: claimed %v ready %v", tool, wantClaimed, wantReady)
		}
		if c := itemIDs(got.Claimed); strings.Join(c, " ") != strings.Join(wantClaimed, " ") {
			t.Errorf("%s claimed: reader %v, the tool %v", tool, c, wantClaimed)
		}
		if r := itemIDs(got.Ready); strings.Join(r, " ") != strings.Join(wantReady, " ") {
			t.Errorf("%s ready: reader %v, the tool %v", tool, r, wantReady)
		}
		blocked := toolIDs(t, tool, "cmd-blocked.json")
		for _, id := range itemIDs(got.Ready) {
			if has(blocked, id) {
				t.Errorf("%s: %s is ready here and blocked for the tool", tool, id)
			}
		}
		if got.BadLines != 0 {
			t.Errorf("%s: %d lines of the tool's own file were not read", tool, got.BadLines)
		}
	}
}

func TestABadLineIsSkippedAndCounted(t *testing.T) {
	data := open("a-1") + "{not json\n" + "\n" + `[1,2]` + "\n" + workLine(`"title":"no id","status":"open"`) +
		workLine(`"id":"a-9","status":"open","priority":"high"`) + open("a-2", `"surprise":{"x":[1]}`)
	got := readWork([]byte(data), workNow)
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != "a-1 a-2" || got.BadLines != 4 {
		t.Fatalf("ready %v bad lines %d", ids, got.BadLines)
	}
	if got := readWork([]byte(strings.ReplaceAll(open("a-1")+open("a-2"), "\n", "\r\n")), workNow); len(got.Ready) != 2 || got.BadLines != 0 {
		t.Fatalf("CRLF lines: %+v", got)
	}
}

func TestALineOfAnotherRecordTypeIsNotAnIssue(t *testing.T) {
	data := workLine(`"_type":"memory","id":"m-1","title":"a fact","status":"open"`) +
		workLine(`"_type":"issue","id":"a-1","title":"x","status":"open"`) + open("a-2")
	got := readWork([]byte(data), workNow)
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != "a-1 a-2" || got.BadLines != 0 {
		t.Fatalf("ready %v bad lines %d", ids, got.BadLines)
	}
}

func TestClaimedNeedsAnAssigneeAndOnlyOpenIsReady(t *testing.T) {
	var data string
	for _, st := range []string{"tombstone", "closed", "pinned", "deferred", "draft", "hooked", "blocked", ""} {
		data += workLine(`"id":"s-` + st + `","title":"x","status":"` + st + `","assignee":"someone"`)
	}
	data += workLine(`"id":"p-1","title":"x","status":"in_progress"`) + workLine(`"id":"p-2","title":"x","status":"in_progress","assignee":""`) +
		workLine(`"id":"p-3","title":"x","status":"in_progress","assignee":"agent-one"`) + open("o-1", `"assignee":"agent-one"`)
	got := readWork([]byte(data), workNow)
	if c, r := itemIDs(got.Claimed), itemIDs(got.Ready); strings.Join(c, " ") != "p-3" || strings.Join(r, " ") != "o-1" {
		t.Fatalf("claimed %v ready %v", c, r)
	}
}

func TestDeferredIntoTheFutureIsNotReadyAndIntoThePastIs(t *testing.T) {
	data := open("d-future", `"defer_until":"2026-12-15T21:30:01Z"`) + open("d-past", `"defer_until":"2026-12-15T21:29:59.5Z"`) +
		open("d-zone", `"defer_until":"2026-12-15T23:00:00+02:00"`) + open("d-null", `"defer_until":null`) +
		open("d-odd", `"defer_until":"next week"`)
	got := readWork([]byte(data), workNow)
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != "d-null d-past d-zone" {
		t.Fatalf("ready %v", ids)
	}
	if got.Unknown != 1 {
		t.Fatalf("a date that cannot be read is not counted: %d", got.Unknown)
	}
}

func TestOnlyABlockingEdgeToAnIssueThatIsNotClosedBlocks(t *testing.T) {
	data := workLine(`"id":"t-open","title":"x","status":"open"`) + workLine(`"id":"t-closed","title":"x","status":"closed"`) +
		workLine(`"id":"t-doing","title":"x","status":"in_progress","assignee":"a"`) + workLine(`"id":"t-gone","title":"x","status":"tombstone"`)
	for _, kind := range []string{"blocks", "conditional-blocks", "waits-for"} {
		data += open("on-open-"+kind, depOn("t-open", kind)) + open("on-closed-"+kind, depOn("t-closed", kind)) +
			open("on-doing-"+kind, depOn("t-doing", kind))
	}
	data += open("rel", depOn("t-open", "related")) + open("found", depOn("t-open", "discovered-from")) +
		open("mixed", depOn("t-closed", "blocks", "t-open", "related", "t-doing", "blocks")) + open("gone", depOn("t-gone", "blocks"))
	got := readWork([]byte(data), workNow)
	want := "found gone on-closed-blocks on-closed-conditional-blocks on-closed-waits-for rel t-open"
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != want {
		t.Fatalf("ready %v", ids)
	}
}

func TestATargetMissingFromTheFileDoesNotBlockAndIsCounted(t *testing.T) {
	data := open("m-1", depOn("nowhere-1", "blocks")) + open("m-2", depOn("nowhere-2", "waits-for", "nowhere-3", "related")) + open("m-3")
	got := readWork([]byte(data), workNow)
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != "m-1 m-2 m-3" || got.Unknown != 2 {
		t.Fatalf("ready %v unknown %d", ids, got.Unknown)
	}
}

func TestATargetInAnotherProjectBlocksAndIsCounted(t *testing.T) {
	data := open("x-1", depOn("external:other:thing", "blocks")) + open("x-2", depOn("external:other:thing", "related")) + open("x-3")
	got := readWork([]byte(data), workNow)
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != "x-2 x-3" || got.Unknown != 1 {
		t.Fatalf("ready %v unknown %d", ids, got.Unknown)
	}
}

// A parent waits for its open children, as br answers; a child waits for whatever its parent waits for.
func TestAChildOfABlockedParentIsNotReady(t *testing.T) {
	data := workLine(`"id":"gate","title":"x","status":"open"`) + open("epic", depOn("gate", "blocks")) +
		open("epic.1", depOn("epic", "parent-child")) + open("epic.1.1", depOn("epic.1", "parent-child")) +
		open("free", depOn()) + open("free.1", depOn("free", "parent-child")) +
		open("loop-a", depOn("loop-b", "parent-child")) + open("loop-b", depOn("loop-a", "parent-child"))
	got := readWork([]byte(data), workNow)
	if ids := itemIDs(got.Ready); strings.Join(ids, " ") != "free.1 gate" {
		t.Fatalf("ready %v", ids)
	}
	closed := strings.Replace(data, `"id":"gate","title":"x","status":"open"`, `"id":"gate","title":"x","status":"closed"`, 1)
	if ids := itemIDs(readWork([]byte(closed), workNow).Ready); strings.Join(ids, " ") != "epic.1.1 free.1" {
		t.Fatalf("with the gate closed: ready %v", ids)
	}
}

func TestReadyAndClaimedComeByPriorityThenID(t *testing.T) {
	data := open("b") + workLine(`"id":"z","title":"x","status":"open","priority":0`) + open("a") +
		workLine(`"id":"n","title":"x","status":"open"`) + workLine(`"id":"c2","title":"x","status":"in_progress","assignee":"a","priority":3`) +
		workLine(`"id":"c1","title":"x","status":"in_progress","assignee":"a","priority":1`)
	got := readWork([]byte(data), workNow)
	var ready, claimed []string
	for _, it := range got.Ready {
		ready = append(ready, it.ID)
	}
	for _, it := range got.Claimed {
		claimed = append(claimed, it.ID)
	}
	if strings.Join(ready, " ") != "n z a b" || strings.Join(claimed, " ") != "c1 c2" {
		t.Fatalf("ready %v claimed %v", ready, claimed)
	}
}

func TestALeaseInThePastIsStillAClaimAndIsMarked(t *testing.T) {
	data := workLine(`"id":"l-old","title":"x","status":"in_progress","assignee":"a","lease_expires_at":"2026-12-15T21:10:48Z"`) +
		workLine(`"id":"l-live","title":"x","status":"in_progress","assignee":"a","lease_expires_at":"2026-12-15T21:31:00Z"`) +
		workLine(`"id":"l-none","title":"x","status":"in_progress","assignee":"a"`) +
		workLine(`"id":"l-odd","title":"x","status":"in_progress","assignee":"a","lease_expires_at":"soon"`)
	got := readWork([]byte(data), workNow)
	expired := map[string]bool{}
	for _, it := range got.Claimed {
		expired[it.ID] = it.LeaseExpired
	}
	if len(expired) != 4 || !expired["l-old"] || expired["l-live"] || expired["l-none"] || expired["l-odd"] {
		t.Fatalf("lease expired: %v", expired)
	}
}
