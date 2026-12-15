package main

import (
	"encoding/json"
	"os"
	"strings"
)

// x-fit (#339): what admission would do, at a call a lesson was shown on, with the entry that was shown.
const (
	fitLookupLimit = 50
	fitLookupTerms = 6
	fitTitleMin    = 20
)

var fitScopes = map[string]string{"rule": "rules", "negative": "negative", "knowledge": "knowledge", "error": "errors"}

func fitTitle(s string) string {
	return pyStrip(strings.TrimRight(strings.ToLower(pyStrip(s)), ".…"))
}

// sameEntry matches by kind and title: a store copy does not keep the ids of the store a session ran against.
func sameEntry(kind, title, otherKind, otherTitle string) bool {
	a, b := fitTitle(title), fitTitle(otherTitle)
	if !strings.EqualFold(kind, otherKind) || a == "" || b == "" {
		return false
	}
	if len(a) > len(b) {
		a, b = b, a
	}
	return a == b || (runeLen(a) >= fitTitleMin && strings.HasPrefix(b, a))
}

type fitStore struct {
	asked   bool
	url     string
	headers map[string]string
	texts   map[string]string
	blocks  map[string]fitBlock
	failed  string
}

type fitBlock struct {
	text string
	full bool
}

func (s *fitStore) search(queries []string) []string {
	out := make([]string, len(queries))
	if !s.asked {
		return out
	}
	var fresh []string
	for _, q := range queries {
		if _, was := s.texts[q]; !was {
			fresh = append(fresh, q)
		}
	}
	if len(fresh) > 0 {
		if s.url == "" {
			s.failed = "store"
			return out
		}
		got, err := prepSearch(s.url, s.headers, fresh)
		if err != nil {
			s.failed = "store"
			return out
		}
		for i, q := range fresh {
			s.texts[q] = got[i]
		}
	}
	for i, q := range queries {
		out[i] = s.texts[q]
	}
	return out
}

// block is the entry's own search block; full says the page was filled without it, so it may sit below the cut.
func (s *fitStore) block(kind, title string) fitBlock {
	key := strings.ToLower(kind) + "\n" + title
	if got, was := s.blocks[key]; was || !s.asked {
		return got
	}
	scope, known := fitScopes[strings.ToLower(kind)]
	if !known {
		s.failed = "kind"
		return fitBlock{}
	}
	var found fitBlock
	if query := strings.Join(prepTerms(title, fitLookupTerms), " "); query != "" {
		if s.url == "" {
			s.failed = "store"
			return fitBlock{}
		}
		got, err := callTools(s.url, s.headers, []toolCall{{"search", map[string]any{
			"query": query, "scope": scope, "limit": fitLookupLimit, "detail": "summary"}}}, prepBudget)
		if err != nil {
			s.failed = "store"
			return fitBlock{}
		}
		blocks := entryBlocks(searchHits(got[0]))
		for _, b := range blocks {
			if k, _, t := entryKey(b); found.text == "" && sameEntry(kind, title, k, t) {
				found.text = b
			}
		}
		found.full = found.text == "" && len(blocks) >= fitLookupLimit
	}
	s.blocks[key] = found
	return found
}

func fitTerms(at *actionTerms, tool string, ti map[string]any, ask, title, body string) []map[string]any {
	out := []map[string]any{}
	add := func(term, from, where string) {
		if where != "" {
			out = append(out, map[string]any{"term": term, "from": from, "where": where, "generic": genericTerm(term)})
		}
	}
	snippet := scoringText(body)
	for _, t := range at.terms {
		switch {
		case termHit(t, title):
			add(t, "action", "title")
		case termHit(t, snippet), at.strong[t] && termHit(t, body):
			add(t, "action", "body")
		}
	}
	lowTitle, lowBody := strings.ToLower(title), strings.ToLower(body)
	lower := func(term, from string) {
		switch {
		case hitLower(term, lowTitle):
			add(term, from, "title")
		case hitLower(term, lowBody):
			add(term, from, "body")
		}
	}
	for _, e := range extraTerms(tool, ti, at) {
		lower(e.term, e.from)
	}
	for _, t := range prepTerms(ask, admitAskTerms) {
		lower(strings.ToLower(t), "ask")
	}
	return out
}

func fitPoint(p *picture, store *fitStore, point map[string]any) map[string]any {
	tool, ti := truthyStr(point["tool_name"]), dict(point["tool_input"])
	if ti == nil {
		ti = map[string]any{}
	}
	var last map[string]any
	if l := dict(point["last"]); truthy(l["tool_name"]) {
		last = l
	}
	entry := dict(point["entry"])
	kind, title := truthyStr(entry["kind"]), truthyStr(entry["title"])
	queries := buildQueries(p, "", last)
	store.failed = ""
	c := &candFile{Version: candVersion, Ask: cutBytes(p.Ask, askMaxBytes), Queries: queries, Texts: store.search(queries)}
	c.index()
	source, offered := "candidates", c
	held := false
	for _, e := range c.Entries {
		held = held || sameEntry(kind, title, e.Kind, e.Title)
	}
	full := false
	if !held {
		got := store.block(kind, title)
		block := got.text
		full = got.full
		source = "store"
		if block == "" {
			source = "line"
			block = "[" + strings.ToUpper(kind) + " #0] " + title
			if fix := truthyStr(entry["fix"]); fix != "" {
				block += "\n  Fix: " + fix
			}
		}
		offered = &candFile{Version: candVersion, Ask: c.Ask, Queries: queries, Texts: append(append([]string{}, c.Texts...), block)}
		offered.index()
	}
	out := map[string]any{"admissible": admissible(tool, ti), "queries": queries, "candidates": len(c.Entries),
		"source": source, "set": len(offered.Entries), "lookup_failed": store.failed, "lookup_full": full}
	at := admitTerms(tool, ti, truthyStr(point["cwd"]))
	extras := extraTerms(tool, ti, at)
	open := fitAnswer(scoreWith(offered, at, extras, c.Ask, nil, 0), scoreWith(c, at, extras, c.Ask, nil, 0), kind, title, at, tool, ti, c.Ask)
	gated := open
	if !admissible(tool, ti) {
		gated = fitAnswer(nil, nil, kind, title, at, tool, ti, c.Ask)
	}
	for k, v := range gated {
		out[k] = v
	}
	out["open"] = open
	return out
}

// fitAnswer is what pick does with the entry among the offered candidates, and what it shows from the hook's own.
func fitAnswer(offered, own []admitted, kind, title string, at *actionTerms, tool string, ti map[string]any, ask string) map[string]any {
	shown := []map[string]string{}
	for _, a := range pick(own, nil) {
		shown = append(shown, map[string]string{"key": a.key(), "title": a.title})
	}
	out := map[string]any{"shown": shown, "admitted": false, "path": "", "score": 0.0, "rank": 0,
		"why": map[string]float64{}, "stands": false, "by_kind": false, "terms": []any{}}
	picked := pick(offered, nil)
	for i, a := range offered {
		if !sameEntry(kind, title, a.kind, a.title) {
			continue
		}
		out["score"], out["rank"], out["why"], out["stands"], out["by_kind"] = a.score, i+1, a.why, a.stands, a.byKind
		out["terms"] = fitTerms(at, tool, ti, ask, a.title, a.body)
		for j, got := range picked {
			if got.key() == a.key() {
				out["admitted"], out["path"] = true, "kind"
				if j == 0 && a.stands {
					out["path"] = "stand-out"
				}
			}
		}
		break
	}
	return out
}

// debugFit answers for each point of one transcript, in order of their cuts.
func debugFit(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	cwd, _ := eventCwd(event)
	var data []byte
	if transcript, _ := event["transcript_path"].(string); transcript != "" {
		var err error
		if data, err = os.ReadFile(transcript); err != nil {
			return 0
		}
	}
	store := &fitStore{asked: truthy(event["search"]), texts: map[string]string{}, blocks: map[string]fitBlock{}}
	if store.asked {
		store.url, store.headers = mcpEndpoint(cwd)
	}
	points, _ := event["points"].([]any)
	var cuts []int
	for _, raw := range points {
		f, _ := asFloat(dict(raw)["upto"])
		upto := int(f)
		if upto < 0 || upto > len(data) || (len(cuts) > 0 && upto < cuts[len(cuts)-1]) {
			return 0
		}
		cuts = append(cuts, upto)
	}
	results := []map[string]any{}
	p, at := newPicture(), 0
	for i, raw := range points {
		if cuts[i] > at {
			p.feed(data[at:cuts[i]])
			at = cuts[i]
		}
		results = append(results, fitPoint(p, store, dict(raw)))
	}
	json.NewEncoder(os.Stdout).Encode(map[string]any{"results": results})
	return 0
}
