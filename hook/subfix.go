package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"strconv"
	"strings"
)

// A fix a subagent made and left unstored is handed to its parent once (#373).
const (
	handoverMax   = 32
	handoverLines = 5
	handoverCmd   = 120
	handoverText  = 160
)

type handover struct {
	Key   string  `json:"key"`
	Agent string  `json:"agent"`
	Type  string  `json:"agent_type,omitempty"`
	At    float64 `json:"ts"`
	Final bool    `json:"final,omitempty"`
	Shown bool    `json:"shown,omitempty"`
	Fix   picFix  `json:"fix"`
}

func handoverPath(cwd, session string) string {
	return homeFile(cwd, "mcm-picture", picSidRE.ReplaceAllString(session, "_")+".handover.jsonl")
}

const handoverTail = 256 << 10

// readTail is the last n bytes of a file from the first whole line; the hand-over file only grows (#383).
func readTail(path string, n int) []byte {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil
	}
	if info.Size() <= int64(n) {
		raw, err := io.ReadAll(f)
		if err != nil {
			return nil
		}
		return raw
	}
	raw := make([]byte, n+1)
	if _, err := f.ReadAt(raw, info.Size()-int64(n)-1); err != nil && err != io.EOF {
		return nil
	}
	cut := bytes.IndexByte(raw, '\n')
	if cut < 0 {
		return []byte{}
	}
	return raw[cut+1:]
}

func readHandovers(path string) []handover {
	raw := readTail(path, handoverTail)
	if raw == nil {
		return nil
	}
	var out []handover
	at := map[string]int{}
	for _, line := range bytes.Split(raw, []byte{'\n'}) {
		var h handover
		if len(line) == 0 || json.Unmarshal(line, &h) != nil || h.Key == "" {
			continue
		}
		if i, ok := at[h.Key]; ok {
			out[i].Final, out[i].Shown = out[i].Final || h.Final, out[i].Shown || h.Shown
			continue
		}
		at[h.Key] = len(out)
		out = append(out, h)
	}
	if len(out) > handoverMax {
		out = out[len(out)-handoverMax:]
	}
	return out
}

func handoverShown(h handover) string { return "sub " + h.Key }

// storedSince is whether the subagent stored the fix after it was written down for its parent.
func storedSince(h handover, cwd, session string) bool {
	if h.Agent == "" {
		return false
	}
	for _, f := range loadPicture(picturePath(cwd, session+":"+h.Agent)).Fixes {
		if h.Agent+" "+fixKey(f) == h.Key {
			return f.Stored
		}
	}
	return false
}

// pendingHandovers are the subagent fixes the main thread has not been handed, oldest first.
func pendingHandovers(event, s map[string]any, cwd string) []handover {
	session, _ := event["session_id"].(string)
	if session == "" || agentID(event) != "" {
		return nil
	}
	shown, _ := s["fix_shown"].([]any)
	var out []handover
	for _, h := range readHandovers(handoverPath(cwd, session)) {
		seen := false
		for _, k := range shown {
			seen = seen || k == handoverShown(h)
		}
		if seen && !h.Shown {
			markHandover(cwd, session, &h)
		}
		if seen || h.Shown || storedSince(h, cwd, session) {
			continue
		}
		out = append(out, h)
	}
	return out
}

// markHandover writes shown into the hand-over file, which has no cap to fall out of (#377).
func markHandover(cwd, session string, h *handover) {
	appendEvent(handoverPath(cwd, session), map[string]any{"key": h.Key, "shown": true})
}

func handoverDraft(h handover) string {
	who := "A subagent"
	if h.Type != "" {
		who += " (" + h.Type + ")"
	}
	return strings.Replace(fixDraft(h.Fix), "A fix was not stored.", who+" made a fix and did not store it.", 1)
}

// handoverNote is one note for every pending hand-over (#388).
func handoverNote(hs []handover) string {
	if len(hs) == 1 {
		return handoverDraft(hs[0])
	}
	out := "[mcm-engine] Subagents made " + strconv.Itoa(len(hs)) + " fixes and did not store them."
	for i, h := range hs {
		if i == handoverLines {
			out += "\n  and " + strconv.Itoa(len(hs)-i) + " more"
			break
		}
		lines := pySplitLines(pyStrip(h.Fix.Text))
		if len(lines) > 1 {
			lines = lines[:1]
		}
		who := ""
		if h.Type != "" {
			who = "(" + h.Type + ") "
		}
		out += "\n  - " + who + "`" + cutRunes(h.Fix.Cmd, handoverCmd) + "` failed with: " +
			cutRunes(strings.Join(lines, ""), handoverText) + "; passed after " + fixEdits(h.Fix)
	}
	return out + "\nAnother session would meet these without help. `add_rule` stores one: the error text, the cause and the change, " +
		"all in `content`. A slip not worth keeping needs no entry."
}

// runSubagentStop asks a stopping subagent once for its unstored fix; what it leaves unstored goes to the parent.
func runSubagentStop(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok || !prepared() {
		return 0
	}
	cwd, ok := eventCwd(event)
	session, _ := event["session_id"].(string)
	agent, own := agentID(event), agentTranscript(event)
	if !ok || session == "" || agent == "" || own == "" {
		return 0
	}
	p := updatePictureAs(own, fixPicturePath(event, cwd, session), true)
	if p == nil {
		return 0
	}
	kind, _ := event["agent_type"].(string)
	kind = cutRunes(kind, briefTypeBytes)
	final := true
	if !truthy(event["stop_hook_active"]) {
		key := agentKey(event)
		sp := statePath(cwd)
		state := readState(sp)
		s, ok := state[key].(map[string]any)
		if !ok {
			s = map[string]any{"builtin_calls": int64(0), "last_reset_at": nowEpoch(), "first_seen_at": nowISO()}
			state[key] = s
		}
		if f := pendingFix(event, s, cwd, 0); f != nil {
			markFix(s, f)
			writeState(sp, state, key)
			appendEvent(eventsPath(cwd), map[string]any{"ts": nowEpoch(), "session_id": session, "action": "fix_draft",
				"at": "subagent_stop", "agent_type": kind, "fix": fixKey(*f)})
			holdWith(fixDraft(*f))
			final = false
		}
	}
	path := handoverPath(cwd, session)
	have := map[string]bool{}
	for _, h := range readHandovers(path) {
		have[h.Key] = h.Final || !final
	}
	for _, f := range p.Fixes {
		if k := agent + " " + fixKey(f); !f.Stored && !have[k] {
			appendEvent(path, map[string]any{"key": k, "agent": agent, "agent_type": kind, "ts": nowEpoch(), "final": final, "fix": f})
		}
	}
	return 0
}
