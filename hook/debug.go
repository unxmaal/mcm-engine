package main

import (
	"bytes"
	"encoding/json"
	"os"
	"sort"
	"strconv"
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
// With "uptos" it reads the transcript once and answers for each cut, in order.
func debugPrepare(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	cwd, _ := eventCwd(event)
	answer := func(queries []string) *candFile {
		out := &candFile{Version: candVersion, Queries: queries, Texts: []string{}, Entries: []candEntry{}}
		if truthy(event["search"]) && len(queries) > 0 {
			if url, headers := mcpEndpoint(cwd); url != "" {
				if texts, err := prepSearch(url, headers, queries); err == nil {
					out.Texts = texts
					out.index()
				}
			}
		}
		out.Texts = nil
		return out
	}
	if given, ok := event["queries"].([]any); ok {
		queries := []string{}
		for _, q := range given {
			if s, ok := q.(string); ok {
				queries = append(queries, s)
			}
		}
		json.NewEncoder(os.Stdout).Encode(answer(queries))
		return 0
	}
	var data []byte
	if transcript, _ := event["transcript_path"].(string); transcript != "" {
		var err error
		if data, err = os.ReadFile(transcript); err != nil {
			return 0
		}
	}
	prompt, _ := event["prompt"].(string)
	var call map[string]any
	if truthy(event["tool_name"]) {
		call = event
	}
	if rounds, ok := event["rounds"].([]any); ok {
		json.NewEncoder(os.Stdout).Encode(replayRounds(event, data, rounds, prompt, cwd))
		return 0
	}
	if cuts, ok := event["uptos"].([]any); ok {
		p, at := newPicture(), 0
		results := []*candFile{}
		for _, c := range cuts {
			f, _ := asFloat(c)
			if upto := int(f); upto > at && upto <= len(data) {
				p.feed(data[at:upto])
				at = upto
			}
			results = append(results, answer(buildQueries(p, prompt, call)))
		}
		json.NewEncoder(os.Stdout).Encode(map[string]any{"results": results})
		return 0
	}
	var p *picture
	if data != nil {
		if upto, ok := asFloat(event["upto"]); ok && int(upto) < len(data) {
			data = data[:int(upto)]
		}
		p = newPicture()
		p.feed(data)
	}
	json.NewEncoder(os.Stdout).Encode(answer(buildQueries(p, prompt, call)))
	return 0
}

// replayRounds runs one lookup per round as prepare would, each with its call, and answers for the rounds named in "uptos".
// "ask_max" replaces the cap (0 lifts it). Each round is reported as one-term asked, loose asked, waiting, listed.
func replayRounds(event map[string]any, data []byte, rounds []any, prompt, cwd string) map[string]any {
	max := prepAskMax
	if f, ok := asFloat(event["ask_max"]); ok {
		max = int(f)
	}
	url, headers := "", map[string]string(nil)
	if truthy(event["search"]) {
		url, headers = mcpEndpoint(cwd)
	}
	p, at := newPicture(), 0
	var prev *candFile
	memo, atCut, costs := map[string]string{}, map[int]*candFile{}, [][]int{}
	for _, r := range rounds {
		in := dict(r)
		f, _ := asFloat(in["upto"])
		upto := int(f)
		if upto > at && upto <= len(data) {
			p.feed(data[at:upto])
			at = upto
		}
		var call map[string]any
		if truthy(in["tool_name"]) {
			call = in
		}
		queries, src := buildQueriesFrom(p, prompt, call)
		known, ask, deferred := planRound(queries, src, prev, roundCap(call, max))
		var need []string
		for _, i := range ask {
			if _, was := memo[queries[i]]; !was {
				need = append(need, queries[i])
			}
		}
		failed := false
		if url != "" && len(need) > 0 {
			texts, err := prepSearch(url, headers, need)
			failed = err != nil
			for i := range texts {
				heads := []string{}
				for _, block := range entryBlocks(texts[i]) {
					heads = append(heads, strings.SplitN(block, "\n", 2)[0])
				}
				memo[need[i]] = strings.Join(heads, "\n")
			}
		}
		loose := 0
		for _, i := range ask {
			if looseKey(queries[i]) != "" {
				loose++
			}
		}
		costs = append(costs, []int{len(ask) - loose, loose, len(deferred), len(queries)})
		if !failed {
			for _, i := range ask {
				known[queries[i]] = memo[queries[i]]
			}
			prev = &candFile{Version: candVersion}
			prev.Queries, prev.Texts = answered(queries, known)
		}
		if prev != nil {
			out := &candFile{Version: candVersion, Queries: prev.Queries, Texts: prev.Texts}
			out.index()
			out.Texts = nil
			atCut[upto] = out
		}
	}
	results := []*candFile{}
	cuts, _ := event["uptos"].([]any)
	for _, c := range cuts {
		f, _ := asFloat(c)
		out := atCut[int(f)]
		if out == nil {
			out = &candFile{Version: candVersion, Queries: []string{}, Entries: []candEntry{}}
		}
		results = append(results, out)
	}
	return map[string]any{"results": results, "rounds": costs}
}

// debugAdmit prepares from the prompt alone, then scores the candidates against the call in the event.
func debugAdmit(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	cwd, _ := eventCwd(event)
	prompt, _ := event["prompt"].(string)
	c := &candFile{Version: candVersion, Ask: prompt, Queries: buildQueries(nil, prompt, nil)}
	if url, headers := mcpEndpoint(cwd); url != "" && len(c.Queries) > 0 {
		if texts, err := prepSearch(url, headers, c.Queries); err == nil {
			c.Texts = texts
			c.index()
		}
	}
	if len(c.Texts) != len(c.Queries) {
		c.Texts = make([]string, len(c.Queries))
	}
	tool, ti := truthyStr(event["tool_name"]), dict(event["tool_input"])
	if ti == nil {
		ti = map[string]any{}
	}
	scored := []map[string]any{}
	for _, a := range scoreCandidates(c, tool, ti, cwd, nil, 0) {
		scored = append(scored, map[string]any{"kind": strings.ToLower(a.kind), "id": a.id, "title": a.title, "score": a.score, "why": a.why, "stands": a.stands, "by_kind": a.byKind})
	}
	shown := []string{}
	for _, a := range admit(c, tool, ti, cwd, nil) {
		shown = append(shown, a.key())
	}
	entries := []map[string]any{}
	for _, e := range c.Entries {
		entries = append(entries, map[string]any{"kind": e.Kind, "id": e.ID, "title": e.Title})
	}
	out := map[string]any{"queries": c.Queries, "candidates": len(c.Entries),
		"entries": entries, "scored": scored, "admitted": shown}
	if without := strList(event["without"]); len(without) > 0 {
		bare := &candFile{Version: candVersion, Ask: c.Ask, Queries: c.Queries}
		for _, text := range c.Texts {
			var keep []string
			for _, block := range entryBlocks(text) {
				_, _, title := entryKey(block)
				drop := false
				for _, w := range without {
					drop = drop || strings.Contains(title, w)
				}
				if !drop {
					keep = append(keep, block)
				}
			}
			bare.Texts = append(bare.Texts, strings.Join(keep, "\n\n"))
		}
		bare.index()
		left := []string{}
		for _, a := range admit(bare, tool, ti, cwd, nil) {
			left = append(left, a.key())
		}
		out["admitted_without"] = left
	}
	json.NewEncoder(os.Stdout).Encode(out)
	return 0
}

func strList(v any) []string {
	var out []string
	if list, ok := v.([]any); ok {
		for _, x := range list {
			if s, ok := x.(string); ok && s != "" {
				out = append(out, s)
			}
		}
	}
	return out
}

// debugFixes replays a whole transcript and lists every fix with the lines it opened and passed on.
func debugFixes(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	transcript, _ := event["transcript_path"].(string)
	data, err := os.ReadFile(transcript)
	if err != nil {
		return 0
	}
	type row struct {
		picFix
		Line       int `json:"line"`
		OpenedLine int `json:"opened_line"`
	}
	p := newPicture()
	p.Side = strings.Contains(slashed(transcript), "/subagents/")
	callLine := map[int64]int{}
	var rows []*row
	byAt := map[string]*row{}
	line := 0
	for len(data) > 0 {
		end := bytes.IndexByte(data, '\n')
		if end < 0 {
			end = len(data) - 1
		}
		line++
		before := p.Calls
		p.feed(data[:end+1])
		data = data[end+1:]
		for c := before + 1; c <= p.Calls; c++ {
			callLine[c] = line
		}
		for _, f := range p.Fixes {
			key := strconv.FormatInt(f.At, 10) + " " + f.Sig
			if r := byAt[key]; r != nil {
				r.Stored = f.Stored
			} else {
				r = &row{picFix: f, Line: line, OpenedLine: callLine[f.Opened]}
				byAt[key] = r
				rows = append(rows, r)
			}
		}
	}
	if rows == nil {
		rows = []*row{}
	}
	json.NewEncoder(os.Stdout).Encode(map[string]any{"fixes": rows, "lines": line, "calls": p.Calls})
	return 0
}
