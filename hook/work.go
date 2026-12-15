package main

import (
	"bytes"
	"encoding/json"
	"os"
	"sort"
	"strings"
	"time"
)

// Work state read from a beads tracker's .beads/issues.jsonl (#356).

const (
	workMaxFileBytes = 8 << 20
	workMaxBytes     = 1200
	workReadyShown   = 3
)

type workItem struct {
	ID, Title, Assignee string
	Priority            int
	LeaseExpired        bool
}

type workState struct {
	Claimed, Ready []workItem
	BadLines       int
	Unknown        int
}

type workDep struct {
	On   string `json:"depends_on_id"`
	Type string `json:"type"`
}

type workIssue struct {
	RecType  *string   `json:"_type"`
	ID       string    `json:"id"`
	Title    string    `json:"title"`
	Status   string    `json:"status"`
	Assignee string    `json:"assignee"`
	Priority int       `json:"priority"`
	Defer    string    `json:"defer_until"`
	Lease    string    `json:"lease_expires_at"`
	Deps     []workDep `json:"dependencies"`
}

var workBlocking = map[string]bool{"blocks": true, "conditional-blocks": true, "waits-for": true}

func workDone(status string) bool { return status == "closed" || status == "tombstone" }

func workIssues(data []byte) ([]workIssue, int) {
	var issues []workIssue
	at := map[string]int{}
	bad := 0
	for _, line := range bytes.Split(data, []byte("\n")) {
		if line = bytes.TrimSpace(line); len(line) == 0 {
			continue
		}
		var is workIssue
		if json.Unmarshal(line, &is) != nil {
			bad++
			continue
		}
		if is.RecType != nil && *is.RecType != "issue" {
			continue
		}
		if is.ID == "" {
			bad++
			continue
		}
		if i, seen := at[is.ID]; seen {
			issues[i] = is
			continue
		}
		at[is.ID] = len(issues)
		issues = append(issues, is)
	}
	return issues, bad
}

// readWork is who holds what and what can be started, by the rule the trackers' own ready commands follow.
func readWork(data []byte, now time.Time) workState {
	issues, bad := workIssues(data)
	out := workState{BadLines: bad}
	status := make(map[string]string, len(issues))
	for _, is := range issues {
		status[is.ID] = is.Status
	}
	blocked, waiting := map[string]bool{}, map[string]bool{}
	for _, is := range issues {
		for _, d := range is.Deps {
			st, known := status[d.On]
			switch {
			case d.Type == "parent-child":
				if !workDone(is.Status) {
					waiting[d.On] = true
				}
			case !workBlocking[d.Type]:
			case strings.HasPrefix(d.On, "external:"):
				blocked[is.ID] = true
				out.Unknown++
			case !known:
				out.Unknown++
			case !workDone(st):
				blocked[is.ID] = true
			}
		}
	}
	for changed := true; changed; {
		changed = false
		for _, is := range issues {
			for _, d := range is.Deps {
				if d.Type == "parent-child" && blocked[d.On] && !blocked[is.ID] {
					blocked[is.ID], changed = true, true
				}
			}
		}
	}
	for _, is := range issues {
		it := workItem{ID: is.ID, Title: is.Title, Assignee: is.Assignee, Priority: is.Priority}
		switch is.Status {
		case "in_progress":
			if is.Assignee == "" {
				continue
			}
			if lease, err := time.Parse(time.RFC3339, is.Lease); err == nil && lease.Before(now) {
				it.LeaseExpired = true
			}
			out.Claimed = append(out.Claimed, it)
		case "open":
			if is.Defer != "" {
				until, err := time.Parse(time.RFC3339, is.Defer)
				if err != nil {
					out.Unknown++
					continue
				}
				if until.After(now) {
					continue
				}
			}
			if !blocked[is.ID] && !waiting[is.ID] {
				out.Ready = append(out.Ready, it)
			}
		}
	}
	for _, list := range [][]workItem{out.Claimed, out.Ready} {
		sort.SliceStable(list, func(a, b int) bool {
			if list[a].Priority != list[b].Priority {
				return list[a].Priority < list[b].Priority
			}
			return list[a].ID < list[b].ID
		})
	}
	return out
}

var workOpen = os.Open

func workShownPath(path string) string { return "" }

func workAge(d time.Duration) string { return "" }

// workBlock is the work-state text for a session in cwd and its event-log row; both empty when there is no file.
func workBlock(cwd string, now time.Time) (string, map[string]any) { return "", nil }
