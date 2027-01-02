package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Write side (#299): a fix the session made and did not store is handed to the agent once.
const (
	fixDraftAfter = 6
	fixShownMax   = 32
	fixDraftCmd   = 160
	fixDraftText  = 240
)

func fixKey(f picFix) string { return strconv.FormatInt(f.At, 10) + " " + f.Sig }

func fixEdits(f picFix) string {
	var names []string
	for _, path := range f.Files {
		names = append(names, filepath.Base(slashed(path)))
	}
	if len(names) > 0 {
		return "edits to " + strings.Join(names, ", ")
	}
	return "an edit"
}

func fixDraft(f picFix) string {
	edits := fixEdits(f)
	lines := pySplitLines(pyStrip(f.Text))
	if len(lines) > 2 {
		lines = lines[:2]
	}
	need := "`add_rule` stores one: the error text, the cause and the change, all in `content`."
	if !f.Reported {
		need = "An entry takes two calls: `report_error` logs the error, which has not been done, and " +
			"`add_rule` stores the error text, the cause and the change, all in `content`."
	}
	out := "[mcm-engine] A fix was not stored. `" + cutRunes(f.Cmd, fixDraftCmd) + "` failed with:\n  " +
		cutRunes(strings.Join(lines, " | "), fixDraftText) + "\nand passed after " + edits + ".\n" +
		"This session has stored no entry for it, so another session would meet it without help. " +
		need
	return out + " A slip not worth keeping needs no entry."
}

func agentID(event map[string]any) string {
	if a, ok := event["agent_id"]; ok && truthy(a) {
		return pyStr(a)
	}
	return ""
}

// agentTranscript is the subagent's own transcript for an event fired inside one, or nothing.
func agentTranscript(event map[string]any) string {
	if own, _ := event["agent_transcript_path"].(string); own != "" {
		return own
	}
	agent := agentID(event)
	transcript, _ := event["transcript_path"].(string)
	if agent == "" || transcript == "" || strings.ContainsAny(agent, `/\`) {
		return ""
	}
	if strings.Contains(slashed(transcript), "/subagents/") {
		return transcript
	}
	return filepath.Join(strings.TrimSuffix(transcript, ".jsonl"), "subagents", "agent-"+agent+".jsonl")
}

// fixPicturePath is the picture a fix draft reads: the subagent's own inside one, else the session's.
func fixPicturePath(event map[string]any, cwd, session string) string {
	if agent := agentID(event); agent != "" {
		return picturePath(cwd, session+":"+agent)
	}
	return picturePath(cwd, session)
}

// pendingFix is the oldest unstored fix at least minAge calls old that this session has not been handed.
func pendingFix(event, s map[string]any, cwd string, minAge int64) *picFix {
	session, _ := event["session_id"].(string)
	if session == "" {
		return nil
	}
	p := loadPicture(fixPicturePath(event, cwd, session))
	if p == nil {
		return nil
	}
	shown, _ := s["fix_shown"].([]any)
	for i := range p.Fixes {
		f := p.Fixes[i]
		if f.Stored || p.Calls-f.At < minAge {
			continue
		}
		seen := false
		for _, k := range shown {
			seen = seen || k == fixKey(f)
		}
		if !seen {
			return &f
		}
	}
	return nil
}

func markFix(s map[string]any, f *picFix) {
	shown, _ := s["fix_shown"].([]any)
	shown = append(shown, fixKey(*f))
	if len(shown) > fixShownMax {
		shown = shown[len(shown)-fixShownMax:]
	}
	s["fix_shown"] = shown
}

// fixNote is the draft for PreToolUse in prepared mode with what to log beside it, or nothing.
func fixNote(event, s map[string]any, cwd string) (out string, rec map[string]any) {
	defer func() {
		if recover() != nil {
			out, rec = "", nil
		}
	}()
	if !prepared() {
		return "", nil
	}
	rec = map[string]any{"at": "pretool"}
	if kind, ok := event["agent_type"].(string); ok && agentID(event) != "" {
		rec["agent_type"] = cutRunes(kind, briefTypeBytes)
	}
	if f := pendingFix(event, s, cwd, fixDraftAfter); f != nil {
		markFix(s, f)
		return fixDraft(*f), rec
	}
	return "", nil
}

// runStop asks once for an unstored fix before the turn ends.
func runStop(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok || !prepared() || truthy(event["stop_hook_active"]) {
		return 0
	}
	cwd, ok := eventCwd(event)
	if !ok {
		return 0
	}
	key := agentKey(event)
	sp := statePath(cwd)
	state := readState(sp)
	s, ok := state[key].(map[string]any)
	if !ok {
		s = map[string]any{"builtin_calls": int64(0), "last_reset_at": nowEpoch(), "first_seen_at": nowISO()}
		state[key] = s
	}
	if transcript, _ := event["transcript_path"].(string); transcript != "" {
		if session, _ := event["session_id"].(string); session != "" {
			updatePicture(transcript, picturePath(cwd, session))
		}
	}
	rec := map[string]any{"ts": nowEpoch(), "session_id": event["session_id"], "action": "fix_draft", "at": "stop"}
	var text string
	if f := pendingFix(event, s, cwd, 0); f != nil {
		markFix(s, f)
		rec["fix"], text = fixKey(*f), fixDraft(*f)
	} else if hs := pendingHandovers(event, s, cwd); len(hs) > 0 {
		for i := range hs {
			markHandover(cwd, pyStr(event["session_id"]), &hs[i])
		}
		rec["at"], rec["agent_type"], rec["fixes"], text = "handover", hs[0].Type, len(hs), handoverNote(hs)
	} else {
		return 0
	}
	writeState(sp, state, key)
	appendEvent(eventsPath(cwd), rec)
	holdWith(text)
	return 0
}

func holdWith(reason string) {
	if raw, err := json.Marshal(map[string]any{"decision": "block", "reason": reason}); err == nil {
		os.Stdout.Write(append(raw, '\n'))
	}
}
