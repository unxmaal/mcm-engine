package main

import (
	"os"
	"regexp"
	"strings"
	"time"
)

const (
	gateLimit      = 2
	gateTimeout    = time.Second
	ambientMax     = 8
	ambientTimeout = time.Second
)

var nonAlnumRE = regexp.MustCompile(`[^A-Za-z0-9]+`)

func gateSearch(topic, cwd string) (text string) {
	defer func() {
		if recover() != nil {
			text = ""
		}
	}()
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return ""
	}
	out, err := callTools(url, headers, []toolCall{{"search", map[string]any{
		"query": topic, "scope": "all", "limit": gateLimit, "detail": "summary"}}}, gateTimeout)
	if err != nil {
		return ""
	}
	return out[0]
}

func ambientQuery(tool string, event map[string]any) string {
	raw := mutatorPathValue(tool, event)
	if raw == nil {
		return ""
	}
	var toks []string
	for _, t := range nonAlnumRE.Split(pyStem(pyStr(raw)), -1) {
		if len(t) > 2 {
			toks = append(toks, t)
		}
	}
	return strings.Join(toks, " ")
}

// parseTopRule is the first "[RULE #id] Title (category)" line and a "File:" line.
func parseTopRule(text string) (title, file string) {
	for _, line := range pySplitLines(text) {
		st := pyStrip(line)
		if title == "" && strings.HasPrefix(st, "[") {
			after := st
			if i := strings.Index(st, "]"); i >= 0 {
				after = pyStrip(st[i+1:])
			}
			title = pyStrip(trailParenRE.ReplaceAllString(after, ""))
		} else if strings.HasPrefix(st, "File:") {
			file = pyStrip(st[len("File:"):])
		}
	}
	if title == "" {
		return "", ""
	}
	return title, file
}

// ambientRecall is one advisory line, or "". Without an HTTP server it does
// nothing: the embedded store is the Python hook's to read.
func ambientRecall(tool string, event, s map[string]any, cwd string) (line string) {
	defer func() {
		if recover() != nil {
			line = ""
		}
	}()
	switch strings.ToLower(pyStrip(os.Getenv("MCM_AMBIENT_RECALL"))) {
	case "1", "true", "on", "yes":
	default:
		return ""
	}
	query := ambientQuery(tool, event)
	if query == "" || prepared() {
		return ""
	}
	suggested, ok := s["ambient_suggested"].([]any)
	if !ok {
		suggested = []any{}
		s["ambient_suggested"] = suggested
	}
	if len(suggested) >= ambientMax {
		return ""
	}
	done := make(chan string, 1)
	go func() {
		defer func() {
			if recover() != nil {
				done <- ""
			}
		}()
		url, headers := mcpEndpoint(cwd)
		if url == "" {
			done <- ""
			return
		}
		out, err := callTools(url, headers, []toolCall{{"search", map[string]any{
			"query": query, "scope": "rules", "limit": 1}}}, 0)
		if err != nil {
			done <- ""
			return
		}
		done <- out[0]
	}()
	text := ""
	select {
	case text = <-done:
	case <-time.After(ambientTimeout):
	}
	title, file := parseTopRule(text)
	key := file
	if key == "" {
		key = title
	}
	if key == "" {
		return ""
	}
	for _, v := range suggested {
		if v == key {
			return ""
		}
	}
	s["ambient_suggested"] = append(suggested, key)
	line = "💡 relevant memory: " + title
	if file != "" {
		line += " (read_rule " + file + ")"
	}
	return line
}
