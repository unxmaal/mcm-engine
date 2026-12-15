package main

import (
	"encoding/json"
	"hash/fnv"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Feedback into ranking (#303): what a shown entry led to, per project, and the weight that follows from it.
const (
	fbVersion       = 1
	fbPriorA        = 1.0
	fbPriorB        = 4.0
	fbWeightLo      = 0.5
	fbWeightHi      = 2.0
	fbSuppressShown = 5
	fbRetryAfter    = 30 * 24 * 3600.0
	fbMaxEntries    = 2000
	fbWindow        = 5
	fbOpenMax       = 32
	fbVerdictMax    = 256
	fbFileMax       = 1 << 20
	fbLockWait      = 50 * time.Millisecond
	fbLessonHead    = "Lessons matching this action"
)

var (
	fbIDRE   = regexp.MustCompile(`\b(RULE|NEGATIVE|ERROR|KNOWLEDGE)(?:/[A-Z_]+)? #(\d+)`)
	fbLineRE = regexp.MustCompile(`^- (RULE|NEGATIVE|ERROR|KNOWLEDGE) #(\d+): (.*)$`)
	fbTailRE = regexp.MustCompile(` \(get_entry\('[a-z]+', \d+\)\)$`)
)

type fbEntry struct {
	Shown   int     `json:"s"`
	Effects int     `json:"e"`
	Last    float64 `json:"t"`
	Hash    string  `json:"h,omitempty"`
}

type fbFile struct {
	Version int                `json:"version"`
	At      float64            `json:"at"`
	Entries map[string]fbEntry `json:"entries"`
}

type fbStats struct{ shown, effects, entries, evicted int }

// picShown is a lesson message whose window of following calls is still open.
type picShown struct {
	Tid    string            `json:"tid"`
	Refs   []string          `json:"refs"`
	Hashes map[string]string `json:"hashes,omitempty"`
	Wait   bool              `json:"wait,omitempty"`
	Failed bool              `json:"failed,omitempty"`
	Left   int               `json:"left"`
	Fetch  map[string]string `json:"fetch,omitempty"`
	Got    []string          `json:"got,omitempty"`
	At     float64           `json:"at"`
}

// picVerdict is one shown entry once its window closed.
type picVerdict struct {
	Ref    string  `json:"ref"`
	Hash   string  `json:"hash,omitempty"`
	Effect bool    `json:"effect,omitempty"`
	At     float64 `json:"at"`
}

// feedbackMode is "off", "shadow" or "live"; anything but the last two words is off.
func feedbackMode() string {
	switch strings.ToLower(pyStrip(os.Getenv("MCM_FEEDBACK"))) {
	case "shadow":
		return "shadow"
	case "live":
		return "live"
	}
	return "off"
}

func fbPath(cwd string) string {
	return filepath.Join(findProjectRoot(cwd), ".claude", "mcm-usefulness.json")
}

func fbWeight(shown, effects int) float64 {
	if shown <= 0 {
		return 1
	}
	prior := fbPriorA / (fbPriorA + fbPriorB)
	w := (float64(effects) + fbPriorA) / (float64(shown) + fbPriorA + fbPriorB) / prior
	return math.Min(math.Max(w, fbWeightLo), fbWeightHi)
}

func titleHash(kind, title string) string {
	h := fnv.New32a()
	h.Write([]byte(lessonTitle(kind, title)))
	return strconv.FormatUint(uint64(h.Sum32()), 16)
}

// judge is the weight of an entry and whether hooks hold it back; an entry with no usable history weighs 1.
func (f *fbFile) judge(ref, hash string, now float64) (float64, bool) {
	if f == nil {
		return 1, false
	}
	e, ok := f.Entries[ref]
	if !ok || hash != "" && e.Hash != "" && e.Hash != hash {
		return 1, false
	}
	return fbWeight(e.Shown, e.Effects), e.Shown >= fbSuppressShown && e.Effects == 0 && now-e.Last < fbRetryAfter
}

func (f *fbFile) add(v picVerdict) {
	e := f.Entries[v.Ref]
	if v.Hash != "" && e.Hash != "" && e.Hash != v.Hash {
		e = fbEntry{}
	}
	e.Shown++
	if v.Effect {
		e.Effects++
	}
	if v.At > e.Last {
		e.Last = v.At
	}
	if v.Hash != "" {
		e.Hash = v.Hash
	}
	f.Entries[v.Ref] = e
}

// fbLoad is the usefulness file, nil when it is missing, broken or another version's.
func fbLoad(path string) *fbFile {
	info, err := os.Stat(path)
	if err != nil || info.Size() > fbFileMax {
		return nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	f := &fbFile{}
	if json.Unmarshal(raw, f) != nil || f.Version != fbVersion || f.Entries == nil {
		return nil
	}
	return f
}

// fbApply adds verdicts to the project's file under its lock; false means nothing was written.
func fbApply(cwd string, verdicts []picVerdict, now float64) (fbStats, bool) {
	path := fbPath(cwd)
	var st fbStats
	if os.MkdirAll(filepath.Dir(path), 0o755) != nil {
		return st, false
	}
	unlock, ok := tryLock(path+".lock", fbLockWait)
	if !ok {
		return st, false
	}
	defer unlock()
	f := fbLoad(path)
	if f == nil {
		f = &fbFile{Version: fbVersion, Entries: map[string]fbEntry{}}
	}
	for _, v := range verdicts {
		f.add(v)
		st.shown++
		if v.Effect {
			st.effects++
		}
	}
	if over := len(f.Entries) - fbMaxEntries; over > 0 {
		refs := make([]string, 0, len(f.Entries))
		for r := range f.Entries {
			refs = append(refs, r)
		}
		sort.Slice(refs, func(i, j int) bool {
			a, b := f.Entries[refs[i]], f.Entries[refs[j]]
			if a.Last != b.Last {
				return a.Last < b.Last
			}
			return refs[i] < refs[j]
		})
		for _, r := range refs[:over] {
			delete(f.Entries, r)
		}
		st.evicted = over
	}
	f.At, st.entries = now, len(f.Entries)
	raw, err := json.Marshal(f)
	return st, err == nil && writeAtomic(path, raw)
}

// feedbackFlush moves the picture's closed showings into the project's file, and keeps them when it cannot.
func feedbackFlush(cwd, session, cache string, p *picture) {
	if p == nil || len(p.Verdicts) == 0 || feedbackMode() == "off" {
		return
	}
	st, ok := fbApply(cwd, p.Verdicts, float64(nowEpoch()))
	if !ok {
		return
	}
	p.Verdicts = nil
	savePicture(cache, p)
	appendEvent(eventsPath(cwd), map[string]any{"ts": nowEpoch(), "session_id": session, "action": "feedback_update",
		"shown": st.shown, "effects": st.effects, "entries": st.entries, "evicted": st.evicted})
}

func fbStamp(rec map[string]any) float64 {
	if s, _ := rec["timestamp"].(string); s != "" {
		if t, err := time.Parse(time.RFC3339, s); err == nil {
			return float64(t.UnixNano()) / 1e9
		}
	}
	return float64(nowEpoch())
}

// fbShown opens a window for each lesson message in a hook's output.
func (p *picture) fbShown(rec, att map[string]any) {
	texts, _ := att["content"].([]any)
	if s, ok := att["content"].(string); ok {
		texts = []any{s}
	}
	tid, _ := att["toolUseID"].(string)
	for _, item := range texts {
		text, _ := item.(string)
		parts := strings.Split(text, "[mcm-engine] ")
		for _, part := range parts[1:] {
			part = pyStrip(part)
			if !strings.HasPrefix(part, fbLessonHead) {
				continue
			}
			sh := picShown{Tid: tid, Left: fbWindow, At: fbStamp(rec), Wait: tid != "", Hashes: map[string]string{}}
			for _, d := range p.Done {
				sh.Wait = sh.Wait && d != tid
			}
			for _, m := range fbIDRE.FindAllStringSubmatch(part, -1) {
				if ref := strings.ToLower(m[1]) + ":" + m[2]; !contains(sh.Refs, ref) {
					sh.Refs = append(sh.Refs, ref)
				}
			}
			for _, line := range strings.Split(part, "\n") {
				if m := fbLineRE.FindStringSubmatch(line); m != nil {
					title := fbTailRE.ReplaceAllString(m[3], "")
					if i := strings.Index(title, " | Fix: "); i >= 0 {
						title = title[:i]
					}
					h := fnv.New32a()
					h.Write([]byte(title))
					sh.Hashes[strings.ToLower(m[1])+":"+m[2]] = strconv.FormatUint(uint64(h.Sum32()), 16)
				}
			}
			if len(sh.Refs) == 0 {
				continue
			}
			if p.Shown = append(p.Shown, sh); len(p.Shown) > fbOpenMax {
				p.Shown = p.Shown[len(p.Shown)-fbOpenMax:]
			}
		}
	}
}

func fbRef(input map[string]any) string {
	kind := ""
	for _, k := range []string{"entity_type", "entry_type", "type", "kind"} {
		if truthy(input[k]) {
			kind = strings.ToLower(truthyStr(input[k]))
			break
		}
	}
	for _, k := range []string{"entry_id", "entity_id", "id"} {
		switch n := input[k].(type) {
		case json.Number:
			return kind + ":" + n.String()
		case string:
			return kind + ":" + n
		case float64:
			return kind + ":" + strconv.FormatFloat(n, 'f', -1, 64)
		}
	}
	return ""
}

// fbCall counts one new call against every open window that has started.
func (p *picture) fbCall(id, suffix string, input map[string]any) {
	if len(p.Shown) == 0 {
		return
	}
	ref := ""
	if suffix == "get_entry" {
		ref = fbRef(input)
	}
	for i := range p.Shown {
		sh := &p.Shown[i]
		if sh.Wait || sh.Left <= 0 {
			continue
		}
		sh.Left--
		if ref != "" && contains(sh.Refs, ref) {
			if sh.Fetch == nil {
				sh.Fetch = map[string]string{}
			}
			sh.Fetch[id] = ref
		}
	}
	p.fbClose()
}

func (p *picture) fbResult(id string, isErr bool) {
	if len(p.Shown) == 0 {
		return
	}
	for i := range p.Shown {
		sh := &p.Shown[i]
		if sh.Wait && sh.Tid == id {
			sh.Wait, sh.Failed = false, isErr
		}
		if ref, was := sh.Fetch[id]; was {
			delete(sh.Fetch, id)
			if !isErr && !contains(sh.Got, ref) {
				sh.Got = append(sh.Got, ref)
			}
		}
	}
	p.fbClose()
}

// fbClose turns each window that has run out into one verdict per entry it showed.
func (p *picture) fbClose() {
	open := p.Shown[:0]
	for _, sh := range p.Shown {
		if sh.Wait || !sh.Failed && (sh.Left > 0 || len(sh.Fetch) > 0) {
			open = append(open, sh)
			continue
		}
		for _, ref := range sh.Refs {
			p.Verdicts = append(p.Verdicts, picVerdict{Ref: ref, Hash: sh.Hashes[ref], At: sh.At, Effect: contains(sh.Got, ref)})
		}
	}
	if p.Shown = open; len(p.Shown) == 0 {
		p.Shown = nil
	}
	if len(p.Verdicts) > fbVerdictMax {
		p.Verdicts = p.Verdicts[len(p.Verdicts)-fbVerdictMax:]
	}
}

type fbItem struct {
	ref        string
	fixed      float64
	weight     float64
	suppressed bool
}

// fbAudit is what an admission event carries so a change can be checked: nil when no entry at hand has a history.
func fbAudit(mode string, fixed, learned []string, items map[string]fbItem) map[string]any {
	entries := []map[string]any{}
	told := false
	for _, ref := range append(append([]string{}, fixed...), learned...) {
		it, ok := items[ref]
		if !ok {
			continue
		}
		delete(items, ref)
		told = told || it.weight != 1 || it.suppressed
		entries = append(entries, map[string]any{"ref": ref, "score": it.fixed, "weight": it.weight,
			"suppressed": it.suppressed, "fixed": contains(fixed, ref), "learned": contains(learned, ref)})
	}
	changed := !sameStrings(fixed, learned)
	if !told && !changed {
		return nil
	}
	return map[string]any{"mode": mode, "changed": changed, "entries": entries}
}

func debugWeight(raw []byte) int {
	var in struct {
		Now     float64 `json:"now"`
		Entries []struct {
			Shown   int     `json:"shown"`
			Effects int     `json:"effects"`
			Last    float64 `json:"last"`
		} `json:"entries"`
	}
	if json.Unmarshal(raw, &in) != nil {
		return 0
	}
	out := []map[string]any{}
	for _, e := range in.Entries {
		f := &fbFile{Version: fbVersion, Entries: map[string]fbEntry{"x": {Shown: e.Shown, Effects: e.Effects, Last: e.Last}}}
		w, sup := f.judge("x", "", in.Now)
		out = append(out, map[string]any{"weight": w, "suppressed": sup})
	}
	json.NewEncoder(os.Stdout).Encode(out)
	return 0
}
