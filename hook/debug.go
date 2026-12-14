package main

import (
	"encoding/json"
	"os"
	"sort"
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
