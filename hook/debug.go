package main

import (
	"encoding/json"
	"os"
	"sort"
	"strings"
)

// Internals printed as JSON, so the suite can compare them with the Python hook's.

func keys(m map[string]bool) []string {
	out := []string{}
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func debugInput(raw []byte) (string, map[string]any, []string) {
	v, _ := decodeJSON(raw)
	in := dict(v)
	var texts []string
	if list, ok := in["texts"].([]any); ok {
		for _, t := range list {
			texts = append(texts, truthyStr(t))
		}
	}
	return truthyStr(in["tool_name"]), dict(in["tool_input"]), texts
}

func debugTerms(raw []byte) int {
	tool, ti, _ := debugInput(raw)
	if ti == nil {
		ti = map[string]any{}
	}
	at := actionTermsFor(tool, ti)
	terms := at.terms
	if terms == nil {
		terms = []string{}
	}
	json.NewEncoder(os.Stdout).Encode(map[string]any{
		"terms": terms, "strong": keys(at.strong), "flags": keys(at.flags), "query": at.query()})
	return 0
}

func debugRank(raw []byte) int {
	tool, ti, texts := debugInput(raw)
	if ti == nil {
		ti = map[string]any{}
	}
	ranked := rankLessons(actionTermsFor(tool, ti), texts)
	out := map[string]any{"keys": []string{}, "scores": []float64{}, "text": ""}
	if len(ranked) > 0 {
		ks, scores := []string{}, []float64{}
		for _, l := range ranked {
			ks = append(ks, l.key())
			scores = append(scores, l.score)
		}
		out = map[string]any{"keys": ks, "scores": scores, "text": renderLessons(ranked)}
	}
	json.NewEncoder(os.Stdout).Encode(out)
	return 0
}

func debugTerm(raw []byte) int {
	v, _ := decodeJSON(raw)
	items, _ := v.([]any)
	results := []any{}
	for _, item := range items {
		in := dict(item)
		text, tool := truthyStr(in["text"]), truthyStr(in["tool"])
		out := map[string]any{}
		switch truthyStr(in["kind"]) {
		case "failure":
			term, why := failureTerm(text, tool)
			out["term"], out["why"], out["signature"] = term, why, failureSignature(text, tool)
		case "prompt":
			term, why := promptTerm(text)
			out["term"], out["why"] = term, why
			out["historical"] = historyRE.MatchString(strings.ReplaceAll(fold(text), "\x02", "\x01"))
		case "context":
			out["context"] = boundedContext(text, truthyStr(in["query"]))
		}
		results = append(results, out)
	}
	json.NewEncoder(os.Stdout).Encode(results)
	return 0
}

// debugPrepare prints the queries for the first upto bytes of a transcript, and with "search" the candidates.
func debugPrepare(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	var p *picture
	if transcript, _ := event["transcript_path"].(string); transcript != "" {
		data, err := os.ReadFile(transcript)
		if err != nil {
			return 0
		}
		if upto, ok := asFloat(event["upto"]); ok && int(upto) < len(data) {
			data = data[:int(upto)]
		}
		p = newPicture()
		p.feed(data)
	}
	prompt, _ := event["prompt"].(string)
	var call map[string]any
	if truthy(event["tool_name"]) {
		call = event
	}
	out := &candFile{Version: candVersion, Queries: buildQueries(p, prompt, call), Texts: []string{}, Entries: []candEntry{}}
	if given, ok := event["queries"].([]any); ok {
		out.Queries = []string{}
		for _, q := range given {
			if s, ok := q.(string); ok {
				out.Queries = append(out.Queries, s)
			}
		}
	}
	if truthy(event["search"]) && len(out.Queries) > 0 {
		cwd, _ := eventCwd(event)
		if url, headers := mcpEndpoint(cwd); url != "" {
			if texts, err := prepSearch(url, headers, out.Queries); err == nil {
				out.Texts = texts
				out.index()
			}
		}
	}
	out.Texts = nil
	json.NewEncoder(os.Stdout).Encode(out)
	return 0
}
