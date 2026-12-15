package main

import "time"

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

func readWork(data []byte, now time.Time) workState { return workState{} }
