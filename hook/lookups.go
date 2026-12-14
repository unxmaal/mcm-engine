package main

// Parts of the PreToolUse hook not ported yet (#294). Each answers as the Python
// hook does when its feature has nothing to say.

type lessonOutcome struct {
	query, status, text string
	ids                 []string
	ms                  int64
}

func gateSearch(topic, cwd string) string { return "" }

func ambientRecall(tool string, event, s map[string]any, cwd string) string { return "" }

func lessonsFor(tool string, event, s map[string]any, cwd string) *lessonOutcome { return nil }
