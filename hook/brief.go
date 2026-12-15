package main

import (
	"encoding/json"
	"os"
	"strconv"
	"strings"
)

// Subagents and compaction (#302): the session's picture goes to a new subagent and comes back after a compaction.
const (
	briefHeader     = "[mcm-engine] From the parent session:"
	compactHeader   = "[mcm-engine] Where this session stood before the compaction (the hook's own record, not the summary):"
	briefMaxBytes   = 1500
	compactMaxBytes = 2000
	briefFailures   = 3
	briefFixes      = 2
	briefEntries    = 3
	briefFiles      = 8
	briefMinScore   = 1.0
	briefTextBytes  = 160
	briefTypeBytes  = 64
)

// storedPicture is the picture on disk, nil when there is none or it does not read whole.
func storedPicture(path string) *picture {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	p := newPicture()
	if json.Unmarshal(raw, p) != nil || p.Version != picVersion || p.Offset < 0 || p.Pending == nil {
		return nil
	}
	return p
}

type briefText struct {
	lines  []string
	size   int
	max    int
	counts map[string]int
}

func newBrief(header string, max int) *briefText {
	return &briefText{lines: []string{header}, size: len(header), max: max, counts: map[string]int{}}
}

// add keeps a whole line or none of it.
func (b *briefText) add(kind, line string) {
	if b.size+1+len(line) > b.max {
		return
	}
	b.lines = append(b.lines, line)
	b.size += 1 + len(line)
	b.counts[kind]++
}

func (b *briefText) text() string { return strings.Join(b.lines, "\n") }

func (b *briefText) record(rec map[string]any) {
	for kind, n := range b.counts {
		rec[kind] = n
	}
	rec["status"], rec["bytes"] = "injected", b.size
}

func briefLine(text string, max int) string {
	var kept []string
	for _, line := range pySplitLines(text) {
		if line = strings.Join(strings.Fields(line), " "); line != "" && len(kept) < 2 {
			kept = append(kept, line)
		}
	}
	return cutRunes(strings.Join(kept, " | "), max)
}

func failureLine(f picFailure) string {
	cmd := picCommandHead(f.Cmd)
	if cmd == "" {
		cmd = f.Sig[strings.Index(f.Sig, ":")+1:]
	}
	return "- Still failing: `" + cmd + "`: " + briefLine(f.Text, briefTextBytes)
}

func fixLine(f picFix) string {
	return "- Fixed, not stored: `" + picCommandHead(f.Cmd) + "` failed with: " + briefLine(f.Text, briefTextBytes) +
		"; passed after " + fixEdits(f)
}

func (b *briefText) failuresAndFixes(p *picture) {
	for i := len(p.Open) - 1; i >= 0 && len(p.Open)-i <= briefFailures; i-- {
		b.add("failures", failureLine(p.Open[i]))
	}
	shown := 0
	for i := len(p.Fixes) - 1; i >= 0 && shown < briefFixes; i-- {
		if !p.Fixes[i].Stored {
			b.add("fixes", fixLine(p.Fixes[i]))
			shown++
		}
	}
}

// briefLessons are the prepared entries that fit the parent's ask, scored as admission scores them with no call.
func briefLessons(p *picture, c *candFile) []lesson {
	if c == nil {
		return nil
	}
	ask := p.Ask
	if ask == "" {
		ask = c.Ask
	}
	var extras []extraTerm
	seen := map[string]bool{}
	add := func(term string, weight float64, from string) {
		t := strings.ToLower(pyStrip(term))
		if runeLen(t) < 3 || stopWords[t] || askStop[t] || seen[t] {
			return
		}
		seen[t] = true
		extras = append(extras, extraTerm{t, weight, from})
	}
	for i, f := range p.Files {
		if i == briefFiles {
			break
		}
		for _, w := range kindWords(f.Path) {
			add(w, 1.5, "kind")
		}
		for _, part := range namePartRE.FindAllString(fileTopic(f.Path), -1) {
			add(part, 1.0, "part")
		}
	}
	var out []lesson
	for _, a := range scoreWith(c, &actionTerms{}, extras, ask, nil, 0) {
		if len(out) < briefEntries && a.score >= briefMinScore && a.why["ask_title"]+a.why["ask_body"] > 0 {
			out = append(out, lesson{kind: a.kind, id: a.id, title: a.title, score: a.score})
		}
	}
	return out
}

func runSubagentStart(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	cwd, ok := eventCwd(event)
	session, _ := event["session_id"].(string)
	if !ok || session == "" {
		return 0
	}
	rec := map[string]any{"ts": nowEpoch(), "session_id": session, "action": "subagent_brief", "status": "none"}
	if kind, ok := event["agent_type"].(string); ok {
		rec["agent_type"] = cutRunes(kind, briefTypeBytes)
	}
	text := subagentBrief(event, cwd, session, rec)
	appendEvent(eventsPath(cwd), rec)
	if text != "" {
		emit(map[string]any{"hookEventName": "SubagentStart", "additionalContext": text})
	}
	return 0
}

func subagentBrief(event map[string]any, cwd, session string, rec map[string]any) (out string) {
	defer func() {
		if recover() != nil {
			out, rec["status"], rec["reason"] = "", "none", "fault"
		}
	}()
	if !prepared() {
		rec["reason"] = "not_prepared"
		return ""
	}
	path := picturePath(cwd, session)
	if storedPicture(path) == nil {
		rec["reason"] = "no_picture"
		return ""
	}
	if transcript, _ := event["transcript_path"].(string); transcript != "" && !strings.Contains(slashed(transcript), "/subagents/") {
		updatePicture(transcript, path)
	}
	p := storedPicture(path)
	if p == nil {
		rec["reason"] = "no_picture"
		return ""
	}
	b := newBrief(briefHeader, briefMaxBytes)
	b.failuresAndFixes(p)
	for _, line := range lessonLines(briefLessons(p, freshCandidates(event, cwd))) {
		b.add("entries", line)
	}
	if len(b.lines) == 1 {
		rec["reason"] = "empty"
		return ""
	}
	b.record(rec)
	return b.text()
}

// compactPicture is the picture as text for the session that was just compacted, or nothing.
func compactPicture(event map[string]any) (out string) {
	defer func() {
		if recover() != nil {
			out = ""
		}
	}()
	cwd, ok := eventCwd(event)
	session, _ := event["session_id"].(string)
	if !ok || session == "" {
		return ""
	}
	rec := map[string]any{"ts": nowEpoch(), "session_id": session, "action": "compact_picture", "status": "none"}
	defer func() { appendEvent(eventsPath(cwd), rec) }()
	path := picturePath(cwd, session)
	if transcript, _ := event["transcript_path"].(string); transcript != "" {
		updatePicture(transcript, path)
	}
	p := storedPicture(path)
	if p == nil {
		rec["reason"] = "no_picture"
		return ""
	}
	b := newBrief(compactHeader, compactMaxBytes)
	if ask := strings.Join(strings.Fields(p.Ask), " "); ask != "" {
		b.add("ask", "- Ask: "+ask)
	}
	b.add("phase", "- Phase: "+p.Phase)
	b.failuresAndFixes(p)
	for i, f := range p.Files {
		if i == briefFiles {
			break
		}
		line := "- File: " + f.Path
		if f.Edits == 1 {
			line += " (1 edit)"
		} else if f.Edits > 1 {
			line += " (" + strconv.Itoa(f.Edits) + " edits)"
		}
		b.add("files", line)
	}
	if b.counts["ask"]+b.counts["failures"]+b.counts["fixes"]+b.counts["files"] == 0 {
		rec["reason"] = "empty"
		return ""
	}
	b.record(rec)
	return b.text()
}
