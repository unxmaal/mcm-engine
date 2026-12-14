package main

// Parts of the PreToolUse hook not ported yet (#294). Each answers as the Python
// hook does when its feature has nothing to say.

type denyPattern struct{ id, kb, reason, replacement string }

func (p *denyPattern) message() string {
	return "[mcm-engine] DENIED (" + p.id + ", " + p.kb + "): " + p.reason + ". Instead: " + p.replacement + "."
}

type lessonOutcome struct {
	query, status, text string
	ids                 []string
	ms                  int64
}

func bashDenial(tool string, event, s map[string]any, cwd string) *denyPattern { return nil }

func gateSearch(topic, cwd string) string { return "" }

func ambientRecall(tool string, event, s map[string]any, cwd string) string { return "" }

func lessonsFor(tool string, event, s map[string]any, cwd string) *lessonOutcome { return nil }
