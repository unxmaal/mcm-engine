//go:build windows

package main

import (
	"os"
	"time"
)

// lockFile holds an exclusively created file for the write. A holder that died is
// ignored after a second, and any failure returns unlocked.
func lockFile(path string) func() {
	held := path + ".held"
	deadline := time.Now().Add(time.Second)
	for {
		f, err := os.OpenFile(held, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
		if err == nil {
			f.Close()
			return func() { os.Remove(held) }
		}
		if time.Now().After(deadline) {
			os.Remove(held)
			return func() {}
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// tryLock is lockFile that gives up after wait and says so. A holder that died is cleared after five seconds.
func tryLock(path string, wait time.Duration) (func(), bool) {
	held := path + ".held"
	deadline := time.Now().Add(wait)
	for {
		f, err := os.OpenFile(held, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
		if err == nil {
			f.Close()
			return func() { os.Remove(held) }, true
		}
		if time.Now().After(deadline) {
			if st, err := os.Stat(held); err == nil && time.Since(st.ModTime()) > 5*time.Second {
				os.Remove(held)
			}
			return nil, false
		}
		time.Sleep(time.Millisecond)
	}
}
