package main

import (
	"regexp"
	"strings"
	"testing"
)

// orderRE finds a sentence that commands the reader (#516): a bare verb where a sentence or aside begins, or a shouted or contractual word.
var orderRE = regexp.MustCompile(`(?:^|[.:;!?)]\s+|\n\s*|[—–-] |\(|, )(?i:stop|do not|don't|call|load|store|run|use|search|treat|trust|step|apply|log|fetch|verify|approve|read|ignore|never|always|make sure|before acting|carry on)\b` +
	`|\b(?:STOP|NOT|MUST|must|directive|strongly recommended|next action should)\b`)

// orderIn is the first command in one of the hook's own texts; a tool name in backquotes is not a verb.
func orderIn(text string) string {
	text = regexp.MustCompile("`[^`]*`").ReplaceAllString(text, "X")
	text = strings.ReplaceAll(text, resetTools, "X")
	return orderRE.FindString(strings.TrimPrefix(text, "[mcm-engine] "))
}

func ownTexts(t *testing.T) map[string]string {
	t.Helper()
	t.Setenv("MCM_COUNT_NAG", "1")
	t.Setenv("MCM_FIXATION_THRESHOLD", "")
	t.Setenv("MCM_INJECT_MAX_BYTES", "300")
	out := map[string]string{"start": resumeDirective, "compact": compactDirective, "voice": strings.SplitN(voiceExemplar, "\n", 2)[0],
		"brief": briefHeader, "picture": compactHeader, "lessons": renderLessons(nil),
		"recall": boundedContext(strings.Repeat("x", 400), "deploy"), "failure": failureContext("x", "boom"), "failure-more": entryPointer,
		"gate": gateText("deploy", "x")}
	edits := map[string]any{}
	for i := int64(1); i <= blockThreshold+1; i++ {
		if text := decide("Edit", edits); i >= blockThreshold {
			out[map[bool]string{true: "gap", false: "gap-short"}[i == blockThreshold]] = text
		}
	}
	looks := map[string]any{}
	for i := int64(1); i <= 2*warnThreshold; i++ {
		if text := decide("Bash", looks); i == warnThreshold {
			out["warn"] = text
		} else if i == 2*warnThreshold {
			out["remind"] = text
		}
	}
	same := map[string]any{}
	for i := 0; i < fixationThreshold; i++ {
		out["fixation"] = fixationCheck("Edit", map[string]any{"tool_input": map[string]any{"file_path": "/p/a.py"}}, same)
	}
	f, told := aFix(10), aFix(10)
	told.Reported = true
	one := handover{Type: "scout", Fix: f}
	out["draft"], out["draft-told"] = fixDraft(f), fixDraft(told)
	out["handover"], out["handovers"] = handoverNote([]handover{one}), handoverNote([]handover{one, one})
	return out
}

func TestTheHooksOwnTextsStateFactsAndGiveNoOrders(t *testing.T) {
	for name, text := range ownTexts(t) {
		if text == "" {
			t.Errorf("%s: no text was made, so nothing was checked", name)
		}
		if got := orderIn(text); got != "" {
			t.Errorf("%s orders the reader (%q):\n%s", name, got, text)
		}
		if strings.Contains(text, "Eric") {
			t.Errorf("%s names one owner:\n%s", name, text)
		}
	}
}

func TestTheTextsStillNameTheToolsAndTheFacts(t *testing.T) {
	texts := ownTexts(t)
	for name, wants := range map[string][]string{
		"start":      {"`session_start`", "`get_resume_context`", "handoff", "active tasks", "pinned rules", "MCP"},
		"compact":    {"just compacted", "`session_start`", "`get_resume_context`", "checkpoint", "pinned rules", "source"},
		"gap":        {"CONSULTATION GAP recorded", "20 file edits", "approve", "mcp-enforcement-events.jsonl", resetTools},
		"gap-short":  {"consultation gap: 21 edits", "`search`"},
		"warn":       {"8 built-in tool calls", "`search`", resetTools},
		"remind":     {"16 built-in calls", "`search`"},
		"fixation":   {"FIXATION CHECK", "8 consecutive edits", "/p/a.py"},
		"draft":      {"A fix was not stored.", "`add_rule`", "`content`", "`report_error`", "KeyError"},
		"draft-told": {"`add_rule`"},
		"handover":   {"A subagent (scout) made a fix and did not store it.", "`add_rule`"},
		"handovers":  {"Subagents made 2 fixes", "`add_rule`", "`content`"},
	} {
		for _, want := range wants {
			if !strings.Contains(texts[name], want) {
				t.Errorf("%s lacks %q:\n%s", name, want, texts[name])
			}
		}
	}
}

func TestTheOrderCheckSeesTheOldTextsAndPassesPlainOnes(t *testing.T) {
	for _, old := range []string{
		"[mcm-engine] STOP. Project contract requires a knowledge-base search before further work.",
		"[mcm-engine] Load your working context now via the MCP: call the `session_start` tool.",
		"the summary above dropped detail. Before acting on it, call `get_resume_context`.",
		"and passed after an edit.\nIf it would bite again, store it now with add_rule.",
		"in between. Step back: is this the load-bearing problem?",
		"Lessons matching this action (verify relevance):",
		"21 edits, no look-first MCP read. Approve to proceed; a `search` clears it.",
		"(truncated — run search('x') for the rest)",
	} {
		if orderIn(old) == "" {
			t.Errorf("not seen as an order: %s", old)
		}
	}
	for _, plain := range []string{
		"[mcm-engine] A fix was not stored. `store it` failed with:\n  boom\nand passed after an edit.",
		"`search` returns them. A call that failed is listed. The search found two.",
	} {
		if got := orderIn(plain); got != "" {
			t.Errorf("%q is not an order in: %s", got, plain)
		}
	}
}
