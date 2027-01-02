package main

import (
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const (
	fbDay       = 24 * 3600.0
	lessonHead  = "[mcm-engine] Lessons matching this action (matched by words, not checked for fit):"
	offRecorded = "{\"hookSpecificOutput\":{\"additionalContext\":\"[mcm-engine] Lessons matching this action (matched by words, not checked for fit):\\n- RULE #7: Every Dockerfile sets USER 65532 before CMD (get_entry('rule', 7))\",\"hookEventName\":\"PreToolUse\"}}\n"
)

func TestTheLearnedWeightIsOneSmoothedRatioClampedAndOneWithNoHistory(t *testing.T) {
	for _, c := range []struct {
		shown, effects int
		want           float64
	}{
		{0, 0, 1}, {1, 0, 5.0 / 6}, {1, 1, 10.0 / 6}, {3, 0, 0.625}, {4, 0, 5.0 / 9}, {5, 0, 0.5}, {50, 0, 0.5},
		{4, 4, 2}, {10, 1, 2.0 / 3}, {10, 2, 1}, {20, 20, 2}, {5, 1, 1},
	} {
		if got := fbWeight(c.shown, c.effects); math.Abs(got-c.want) > 1e-12 {
			t.Errorf("shown %d effects %d: %v, want %v", c.shown, c.effects, got, c.want)
		}
	}
	var none *fbFile
	if w, sup := none.judge("rule:1", "", 0); w != 1 || sup {
		t.Errorf("no file: %v %v", w, sup)
	}
	f := &fbFile{Version: fbVersion, Entries: map[string]fbEntry{}}
	if w, sup := f.judge("rule:1", "abc", 0); w != 1 || sup {
		t.Errorf("no history: %v %v", w, sup)
	}
}

func TestFiveShowingsWithNoEffectSuppressUntilThirtyDaysOrAChangedTitle(t *testing.T) {
	now := 1000 * fbDay
	f := &fbFile{Version: fbVersion, Entries: map[string]fbEntry{
		"rule:1": {Shown: 5, Effects: 0, Last: now - fbDay, Hash: "aaaa"},
		"rule:2": {Shown: 4, Effects: 0, Last: now - fbDay},
		"rule:3": {Shown: 9, Effects: 1, Last: now - fbDay},
		"rule:4": {Shown: 5, Effects: 0, Last: now - 31*fbDay, Hash: "aaaa"},
	}}
	for ref, want := range map[string]bool{"rule:1": true, "rule:2": false, "rule:3": false, "rule:4": false} {
		if _, sup := f.judge(ref, "aaaa", now); sup != want {
			t.Errorf("%s suppressed %v, want %v", ref, sup, want)
		}
	}
	if w, sup := f.judge("rule:1", "bbbb", now); sup || w != 1 {
		t.Errorf("a changed title starts over: %v %v", w, sup)
	}
	if _, sup := f.judge("rule:1", "", now); !sup {
		t.Error("an unknown title is not a changed one")
	}
	f.add(picVerdict{Ref: "rule:1", Hash: "bbbb", At: now})
	if e := f.Entries["rule:1"]; e.Shown != 1 || e.Effects != 0 || e.Hash != "bbbb" {
		t.Errorf("counts after a changed title: %+v", e)
	}
	f.add(picVerdict{Ref: "rule:4", Hash: "aaaa", At: now})
	if _, sup := f.judge("rule:4", "aaaa", now+fbDay); !sup {
		t.Error("the second chance was used and had no effect")
	}
}

func TestTheFileKeepsTwoThousandEntriesAndDropsTheLongestUnseen(t *testing.T) {
	root := project(t)
	var vs []picVerdict
	for i := 0; i < fbMaxEntries+5; i++ {
		vs = append(vs, picVerdict{Ref: fmt.Sprintf("rule:%d", i), At: float64(1000 + i), Effect: i%2 == 0})
	}
	stats, ok := fbApply(root, vs, 5000)
	if !ok || stats.evicted != 5 {
		t.Fatalf("apply: %+v %v", stats, ok)
	}
	f := fbLoad(fbPath(root))
	if f == nil || len(f.Entries) != fbMaxEntries {
		t.Fatalf("entries: %v", f)
	}
	if _, was := f.Entries["rule:4"]; was {
		t.Error("the oldest stayed")
	}
	if e := f.Entries["rule:6"]; e.Shown != 1 || e.Effects != 1 || e.Last != 1006 {
		t.Errorf("rule:6 %+v", e)
	}
}

func TestABrokenOrForeignFileMeansWeightOneAndSilence(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_FEEDBACK", "live")
	writeCandidates(t, root, float64(nowEpoch()), dockerRule, pytestRule)
	for name, raw := range map[string]string{
		"corrupt": "{not json", "version": `{"version":99,"entries":{"rule:7":{"s":9,"e":0,"t":1e12}}}`,
		"shape": `{"version":1,"entries":[1,2]}`, "empty": "",
	} {
		if err := os.WriteFile(fbPath(root), []byte(raw), 0o644); err != nil {
			t.Fatal(err)
		}
		if f := fbLoad(fbPath(root)); f != nil {
			t.Errorf("%s: loaded %+v", name, f)
		}
		os.Remove(statePath(root))
		os.Remove(eventsPath(root))
		out := captured(t, func() {
			runPreToolUse(preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, "Dockerfile"), "content": "x\n"}))
		})
		if out != offRecorded {
			t.Errorf("%s: %q", name, out)
		}
		if ev, _ := os.ReadFile(eventsPath(root)); strings.Contains(string(ev), "feedback") {
			t.Errorf("%s: the event speaks of feedback: %s", name, ev)
		}
	}
}

func TestAHeldLockSkipsTheWriteAndKeepsTheVerdicts(t *testing.T) {
	root := project(t)
	unlock, ok := tryLock(fbPath(root)+".lock", time.Second)
	if !ok {
		t.Fatal("no lock")
	}
	if _, ok := fbApply(root, []picVerdict{{Ref: "rule:1", At: 5}}, 10); ok {
		t.Error("wrote under a held lock")
	}
	if _, err := os.Stat(fbPath(root)); err == nil {
		t.Error("a file appeared")
	}
	unlock()
	if _, ok := fbApply(root, []picVerdict{{Ref: "rule:1", At: 5}}, 10); !ok {
		t.Error("no write after the lock was let go")
	}
}

func useless(t *testing.T, root string, refs ...string) {
	t.Helper()
	f := &fbFile{Version: fbVersion, Entries: map[string]fbEntry{}}
	for _, r := range refs {
		f.Entries[r] = fbEntry{Shown: 5, Last: float64(nowEpoch())}
	}
	raw, _ := json.Marshal(f)
	if err := os.WriteFile(fbPath(root), raw, 0o644); err != nil {
		t.Fatal(err)
	}
}

func writeDocker(t *testing.T, root string) string {
	t.Helper()
	return captured(t, func() {
		runPreToolUse(preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, "Dockerfile"), "content": "x\n"}))
	})
}

func TestOffIsTheDefaultAndItsOutputIsTheRecordedOne(t *testing.T) {
	for _, mode := range []string{"", "off", "0", "maybe"} {
		root := project(t)
		t.Setenv("MCM_PREPARED", "1")
		t.Setenv("MCM_MCP_URL", "")
		t.Setenv("MCM_FEEDBACK", mode)
		writeCandidates(t, root, float64(nowEpoch()), dockerRule, pytestRule)
		useless(t, root, "rule:7")
		before, _ := os.ReadFile(fbPath(root))
		if out := writeDocker(t, root); out != offRecorded {
			t.Errorf("mode %q: %q", mode, out)
		}
		rec := fbEvent(t, root, "lessons")
		delete(rec, "ts")
		delete(rec, "ms")
		delete(rec, "query")
		got, _ := json.Marshal(rec)
		if want := `{"action":"lessons","ids":["rule:7"],"session_id":"s1","status":"injected","tool":"Write"}`; string(got) != want {
			t.Errorf("mode %q event: %s", mode, got)
		}
		tr := filepath.Join(root, "t.jsonl")
		os.WriteFile(tr, []byte(shownThenFetched("rule", "7", 5)), 0o644)
		prepare(map[string]any{"session_id": "s1", "cwd": root, "transcript_path": tr})
		after, _ := os.ReadFile(fbPath(root))
		if string(after) != string(before) {
			t.Errorf("mode %q: off wrote the file", mode)
		}
		pic, _ := os.ReadFile(picturePath(root, "s1"))
		if strings.Contains(string(pic), "verdicts") || strings.Contains(string(pic), "shown") {
			t.Errorf("mode %q: the picture tracks showings: %s", mode, pic)
		}
		if ev, _ := os.ReadFile(eventsPath(root)); strings.Contains(string(ev), "feedback") {
			t.Errorf("mode %q: %s", mode, ev)
		}
	}
}

func fbEvent(t *testing.T, root, action string) map[string]any {
	t.Helper()
	raw, _ := os.ReadFile(eventsPath(root))
	var found map[string]any
	for _, line := range strings.Split(string(raw), "\n") {
		var rec map[string]any
		if json.Unmarshal([]byte(line), &rec) == nil && rec["action"] == action {
			found = rec
		}
	}
	return found
}

func TestShadowLogsWhatWouldChangeAndChangesNothing(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_FEEDBACK", "shadow")
	writeCandidates(t, root, float64(nowEpoch()), dockerRule, pytestRule)
	useless(t, root, "rule:7")
	if out := writeDocker(t, root); out != offRecorded {
		t.Errorf("shadow changed the output: %q", out)
	}
	fb := dict(fbEvent(t, root, "lessons")["feedback"])
	if fb == nil || fb["mode"] != "shadow" || fb["changed"] != true {
		t.Fatalf("audit: %v", fb)
	}
	entries, _ := fb["entries"].([]any)
	if len(entries) != 1 {
		t.Fatalf("entries: %v", entries)
	}
	e := dict(entries[0])
	if e["ref"] != "rule:7" || e["suppressed"] != true || e["fixed"] != true || e["learned"] != false || e["weight"] != 0.5 {
		t.Errorf("entry: %v", e)
	}
	if s, _ := e["score"].(float64); s <= 0 {
		t.Errorf("the fixed score is missing: %v", e)
	}
}

func TestLiveHoldsBackASuppressedEntryAndSaysSoInTheEvent(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_FEEDBACK", "live")
	writeCandidates(t, root, float64(nowEpoch()), dockerRule, pytestRule)
	useless(t, root, "rule:7")
	if out := writeDocker(t, root); strings.Contains(out, "RULE #7") {
		t.Errorf("a suppressed entry was shown: %q", out)
	}
	rec := fbEvent(t, root, "lessons")
	fb := dict(rec["feedback"])
	if rec["status"] != "none" || fb == nil || fb["mode"] != "live" || fb["changed"] != true {
		t.Errorf("event: %v", rec)
	}
	other := captured(t, func() {
		runPreToolUse(preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, "tests/test_a.py"), "content": "x\n"}))
	})
	if !strings.Contains(other, "RULE #11") {
		t.Errorf("an entry with no history was held back: %q", other)
	}
	if rec := fbEvent(t, root, "lessons"); rec["status"] != "injected" || rec["feedback"] != nil {
		t.Errorf("nothing to audit, yet the event carries it: %v", rec)
	}
}

func TestASuppressedEntryIsPickedByNeitherPath(t *testing.T) {
	scored := []admitted{{kind: "RULE", id: "1", stands: true, suppressed: true}, {kind: "RULE", id: "2", byKind: true, suppressed: true},
		{kind: "RULE", id: "3", stands: true}, {kind: "RULE", id: "4", byKind: true}}
	if got := pick(scored, nil); keysOf(got) != "rule:3,rule:4" {
		t.Errorf("picked %s", keysOf(got))
	}
}

func TestTheWeightMultipliesTheFixedScoreSoAnEffectiveEntryRanksUp(t *testing.T) {
	second := strings.ReplaceAll(dockerRule, "#7]", "#8]")
	c := cands(dockerRule, second)
	input := map[string]any{"file_path": "/repo/Dockerfile", "content": "FROM x\n"}
	fixed := pick(scoreCandidates(c, "Write", input, "", nil, 0), nil)
	if keysOf(fixed) != "rule:7,rule:8" {
		t.Fatalf("fixed order: %s", keysOf(fixed))
	}
	fb := &fbFile{Version: fbVersion, Entries: map[string]fbEntry{"rule:8": {Shown: 4, Effects: 4, Last: 10}}}
	scored := scoreCandidates(c, "Write", input, "", fb, 20)
	if got := pick(scored, nil); keysOf(got) != "rule:8,rule:7" {
		t.Errorf("learned order: %s", keysOf(got))
	}
	for _, a := range scored {
		want := map[string]float64{"rule:7": 1, "rule:8": 2}[a.key()]
		if a.weight != want || math.Abs(a.score-a.fixed*want) > 1e-12 || a.fixed <= 0 {
			t.Errorf("%s: fixed %v weight %v score %v", a.key(), a.fixed, a.weight, a.score)
		}
	}
}

func use(id, name string, input map[string]any) string {
	raw, _ := json.Marshal(map[string]any{"type": "assistant", "message": map[string]any{"role": "assistant",
		"content": []any{map[string]any{"type": "tool_use", "id": id, "name": name, "input": input}}}})
	return string(raw) + "\n"
}

func result(id string, isErr bool) string {
	raw, _ := json.Marshal(map[string]any{"type": "user", "message": map[string]any{"role": "user",
		"content": []any{map[string]any{"type": "tool_result", "tool_use_id": id, "content": "done", "is_error": isErr}}}})
	return string(raw) + "\n"
}

func lessonShown(tid string, lines ...string) string {
	raw, _ := json.Marshal(map[string]any{"type": "attachment", "timestamp": "2026-12-01T00:00:00.000Z",
		"attachment": map[string]any{"type": "hook_additional_context", "hookEvent": "PreToolUse", "toolUseID": tid,
			"content": []any{lessonHead + "\n" + strings.Join(lines, "\n")}}})
	return string(raw) + "\n"
}

func lessonLine(kind, id string) string {
	return "- " + strings.ToUpper(kind) + " #" + id + ": A title | Fix: do it (get_entry('" + kind + "', " + id + "))"
}

func fetch(id, kind, entry string) string {
	return use(id, "mcp__mcm-engine__get_entry", map[string]any{"entity_type": kind, "entry_id": json.Number(entry)})
}

func reads(from, n int) string {
	out := ""
	for i := from; i < from+n; i++ {
		id := fmt.Sprintf("r%d", i)
		out += use(id, "Read", map[string]any{"file_path": "/x"}) + result(id, false)
	}
	return out
}

// shownThenFetched is a lesson on one entry, its call, then a fetch of the entry as the nth call after.
func shownThenFetched(kind, id string, nth int) string {
	return use("w1", "Write", map[string]any{"file_path": "/repo/Dockerfile"}) + lessonShown("w1", lessonLine(kind, id)) +
		result("w1", false) + reads(0, nth-1) + fetch("g1", kind, id) + result("g1", false) + reads(100, fbWindow)
}

func verdictsOf(t *testing.T, transcript string) []picVerdict {
	t.Helper()
	t.Setenv("MCM_FEEDBACK", "shadow")
	p := newPicture()
	p.feed([]byte(transcript))
	return p.Verdicts
}

func TestAnEffectIsAFetchOfTheShownEntryWithinFiveCallsOfACallThatRan(t *testing.T) {
	head := use("w1", "Write", map[string]any{"file_path": "/repo/Dockerfile"}) +
		lessonShown("w1", lessonLine("rule", "7"), lessonLine("negative", "44"))
	one := func(v []picVerdict, ref string) (picVerdict, bool) {
		for _, x := range v {
			if x.Ref == ref {
				return x, true
			}
		}
		return picVerdict{}, false
	}
	for name, c := range map[string]struct {
		tail         string
		closed       bool
		rule7, neg44 bool
	}{
		"fetched at once":     {result("w1", false) + fetch("g1", "rule", "7") + result("g1", false) + reads(0, 4), true, true, false},
		"fetched as fifth":    {result("w1", false) + reads(0, 4) + fetch("g1", "negative", "44") + result("g1", false), true, false, true},
		"fetched as sixth":    {result("w1", false) + reads(0, 5) + fetch("g1", "rule", "7") + result("g1", false), true, false, false},
		"never fetched":       {result("w1", false) + reads(0, 5), true, false, false},
		"the call failed":     {result("w1", true) + fetch("g1", "rule", "7") + result("g1", false) + reads(0, 4), true, false, false},
		"the fetch failed":    {result("w1", false) + fetch("g1", "rule", "7") + result("g1", true) + reads(0, 4), true, false, false},
		"another entry":       {result("w1", false) + fetch("g1", "rule", "8") + result("g1", false) + reads(0, 4), true, false, false},
		"window still open":   {result("w1", false) + fetch("g1", "rule", "7") + result("g1", false) + reads(0, 3), false, false, false},
		"no result yet":       {reads(0, 6), false, false, false},
		"siblings before it":  {reads(0, 4) + result("w1", false) + reads(10, 4), false, false, false},
		"siblings then fetch": {reads(0, 4) + result("w1", false) + reads(10, 4) + fetch("g1", "rule", "7") + result("g1", false), true, true, false},
	} {
		v := verdictsOf(t, head+c.tail)
		if (len(v) == 2) != c.closed || !c.closed && len(v) != 0 {
			t.Errorf("%s: %d verdicts", name, len(v))
			continue
		}
		if !c.closed {
			continue
		}
		a, _ := one(v, "rule:7")
		b, _ := one(v, "negative:44")
		if a.Effect != c.rule7 || b.Effect != c.neg44 {
			t.Errorf("%s: rule:7 %v negative:44 %v", name, a.Effect, b.Effect)
		}
		if a.At != 1796083200 || a.Hash != titleHash("RULE", "A title") {
			t.Errorf("%s: at %v hash %q", name, a.At, a.Hash)
		}
	}
	twice := use("w1", "Write", map[string]any{}) + lessonShown("w1", lessonLine("rule", "7")) + result("w1", false) +
		use("w1", "Write", map[string]any{}) + reads(0, 5)
	if v := verdictsOf(t, twice); len(v) != 1 || v[0].Effect {
		t.Errorf("a repeated record of the hooked call: %+v", v)
	}
	other := strings.Replace(lessonShown("w1", lessonLine("rule", "7")), "Lessons matching this action", "This request references prior work", 1)
	if v := verdictsOf(t, use("w1", "Write", map[string]any{})+other+result("w1", false)+reads(0, 5)); len(v) != 0 {
		t.Errorf("a recall is not a lesson: %+v", v)
	}
}

func TestPrepareMovesClosedShowingsIntoTheFileOnce(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_FEEDBACK", "shadow")
	tr := filepath.Join(root, "t.jsonl")
	os.WriteFile(tr, []byte(shownThenFetched("rule", "7", 2)), 0o644)
	ev := map[string]any{"session_id": "s1", "cwd": root, "transcript_path": tr}
	prepare(ev)
	prepare(ev)
	f := fbLoad(fbPath(root))
	if f == nil || f.Entries["rule:7"].Shown != 1 || f.Entries["rule:7"].Effects != 1 || f.Entries["rule:7"].Last != 1796083200 {
		t.Fatalf("file: %+v", f)
	}
	rec := fbEvent(t, root, "feedback_update")
	if rec == nil || rec["shown"] != 1.0 || rec["effects"] != 1.0 || rec["entries"] != 1.0 || rec["evicted"] != 0.0 {
		t.Errorf("event: %v", rec)
	}
	for k := range rec {
		if !has([]string{"ts", "session_id", "action", "shown", "effects", "entries", "evicted"}, k) {
			t.Errorf("the update event carries %q", k)
		}
	}
	raw, _ := os.ReadFile(eventsPath(root))
	if n := strings.Count(string(raw), "feedback_update"); n != 1 {
		t.Errorf("%d update events", n)
	}
	unlock, _ := tryLock(fbPath(root)+".lock", time.Second)
	more := shownThenFetched("rule", "7", 9)
	more = strings.ReplaceAll(strings.ReplaceAll(more, `"w1"`, `"w2"`), `"g1"`, `"g2"`)
	more = strings.ReplaceAll(strings.ReplaceAll(more, `"id":"r`, `"id":"q`), `"tool_use_id":"r`, `"tool_use_id":"q`)
	fh, _ := os.OpenFile(tr, os.O_APPEND|os.O_WRONLY, 0o644)
	fh.WriteString(more)
	fh.Close()
	prepare(ev)
	if f := fbLoad(fbPath(root)); f.Entries["rule:7"].Shown != 1 {
		t.Errorf("wrote under a held lock: %+v", f.Entries)
	}
	unlock()
	prepare(ev)
	if e := fbLoad(fbPath(root)).Entries["rule:7"]; e.Shown != 2 || e.Effects != 1 {
		t.Errorf("the held verdict was lost: %+v", e)
	}
}

func TestTheWeightCommandAnswersForCountsItIsGiven(t *testing.T) {
	out := captured(t, func() {
		debugWeight([]byte(`{"now": 4000000, "entries": [{"shown":0,"effects":0},{"shown":5,"effects":0,"last":3999000},
			{"shown":5,"effects":0,"last":1000000},{"shown":7,"effects":3,"last":3999000}]}`))
	})
	var got []map[string]any
	if json.Unmarshal([]byte(out), &got) != nil || len(got) != 4 {
		t.Fatalf("output: %q", out)
	}
	want := []struct {
		w   float64
		sup bool
	}{{1, false}, {0.5, true}, {0.5, false}, {4.0 / 12 / 0.2, false}}
	for i, w := range want {
		if math.Abs(got[i]["weight"].(float64)-w.w) > 1e-12 || got[i]["suppressed"] != w.sup {
			t.Errorf("%d: %v", i, got[i])
		}
	}
}

func TestAFullFileIsStillSmallEnoughToReadOnTheBlockingPath(t *testing.T) {
	f := &fbFile{Version: fbVersion, Entries: map[string]fbEntry{}}
	for i := 0; i < fbMaxEntries; i++ {
		f.Entries[fmt.Sprintf("negative:%d", 100000+i)] = fbEntry{Shown: 12, Effects: 3, Last: 1765000000.5, Hash: "0123abcd"}
	}
	raw, _ := json.Marshal(f)
	if len(raw) > 200*1024 {
		t.Errorf("a full file is %d bytes", len(raw))
	}
}

func TestLessonsLookedUpInlineFollowTheSameSwitch(t *testing.T) {
	root := project(t)
	useless(t, root, "rule:7")
	at := &actionTerms{terms: []string{"dockerfile", "user", "cmd"}, strong: map[string]bool{"dockerfile": true, "user": true, "cmd": true}}
	run := func(mode string) *lessonOutcome {
		t.Setenv("MCM_FEEDBACK", mode)
		return finishLessons(at, []string{dockerRule}, map[string]any{}, &lessonOutcome{ids: []string{}}, root)
	}
	if out := run("off"); out.status != "injected" || out.feedback != nil {
		t.Errorf("off: %+v", out)
	}
	if out := run("shadow"); out.status != "injected" || out.feedback == nil || out.feedback["changed"] != true {
		t.Errorf("shadow: %+v", out)
	}
	if out := run("live"); out.status != "none" || out.text != "" || out.feedback == nil {
		t.Errorf("live: %+v", out)
	}
}
