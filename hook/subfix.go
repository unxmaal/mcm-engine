package main

import (
	"bytes"
	"encoding/json"
	"os"
	"strings"
)

// A fix a subagent made and left unstored is handed to its parent once (#373).
const handoverMax = 32

type handover struct {
	Key  string `json:"key"`
	Type string `json:"agent_type,omitempty"`
	Fix  picFix `json:"fix"`
}

func handoverPath(cwd, session string) string {
	return homeFile(cwd, "mcm-picture", picSidRE.ReplaceAllString(session, "_")+".handover.jsonl")
}

func readHandovers(path string) []handover {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []handover
	for _, line := range bytes.Split(raw, []byte{'\n'}) {
		var h handover
		if len(line) > 0 && json.Unmarshal(line, &h) == nil && h.Key != "" {
			out = append(out, h)
		}
	}
	if len(out) > handoverMax {
		out = out[len(out)-handoverMax:]
	}
	return out
}

func handoverShown(h handover) string { return "sub " + h.Key }

// pendingHandover is the oldest subagent fix the main thread has not been handed, or nothing.
func pendingHandover(event, s map[string]any, cwd string) *handover {
	session, _ := event["session_id"].(string)
	if session == "" || agentID(event) != "" {
		return nil
	}
	shown, _ := s["fix_shown"].([]any)
	for _, h := range readHandovers(handoverPath(cwd, session)) {
		seen := false
		for _, k := range shown {
			seen = seen || k == handoverShown(h)
		}
		if !seen {
			return &h
		}
	}
	return nil
}

func markHandover(s map[string]any, h *handover) {
	shown, _ := s["fix_shown"].([]any)
	shown = append(shown, handoverShown(*h))
	if len(shown) > fixShownMax {
		shown = shown[len(shown)-fixShownMax:]
	}
	s["fix_shown"] = shown
}

func handoverDraft(h handover) string {
	who := "A subagent"
	if h.Type != "" {
		who += " (" + h.Type + ")"
	}
	return strings.Replace(fixDraft(h.Fix), "A fix was not stored.", who+" made a fix and did not store it.", 1)
}

// runSubagentStop asks a stopping subagent once for its unstored fix; what is still unstored after that goes to the parent.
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
			return 0
		}
	}
	path := handoverPath(cwd, session)
	have := map[string]bool{}
	for _, h := range readHandovers(path) {
		have[h.Key] = true
	}
	for _, f := range p.Fixes {
		if k := agent + " " + fixKey(f); !f.Stored && !have[k] {
			appendEvent(path, map[string]any{"key": k, "agent_type": kind, "fix": f})
		}
	}
	return 0
}

var handoverWait int64 = 45
