//go:build !windows

package main

import (
	"os"
	"syscall"
	"time"
)

// tryLock is lockFile that gives up after wait and says so.
func tryLock(path string, wait time.Duration) (func(), bool) {
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return nil, false
	}
	deadline := time.Now().Add(wait)
	for syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
		if time.Now().After(deadline) {
			f.Close()
			return nil, false
		}
		time.Sleep(time.Millisecond)
	}
	return func() { f.Close() }, true
}

// lockFile takes the same flock the Python hook takes. It returns unlocked on any failure.
func lockFile(path string) func() {
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return func() {}
	}
	syscall.Flock(int(f.Fd()), syscall.LOCK_EX)
	return func() { f.Close() }
}

// lockBeat is for the lock that ages (Windows); a flock is held for as long as the file is open.
func lockBeat(string) func() { return func() {} }
